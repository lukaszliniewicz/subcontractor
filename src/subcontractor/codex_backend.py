"""Codex threads, presented as the sessions the controller works with.

The controller drives a run through OpenCode's session routes. ``CodexBackend``
answers the same routes for sessions that live in Codex, so waiting, retries,
stall recovery, cancelling and retention work alike for both. A Codex session
is a thread; its ID is the thread's, behind ``codex_``.

What a thread looks like as a session:

* Each turn becomes the user messages that went into it, one assistant message
  (text, reasoning and tool calls in order) and, once it ends, an ``idle``
  message with the outcome. Turn IDs sort by time, so the messages' do too.
* ``plan`` runs read-only and never asks. ``build`` may write in its folder and
  asks before it does more; the question is a pending permission. Neither gets
  the MCP servers, apps and plugins of the user's own Codex: the sandbox does
  not hold those, and this service may well be among them.
* A prompt sent while a turn runs either steers it or waits here for its end.
  Waiting prompts are not saved: a restart of the service loses them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx

from subcontractor.codex_client import CodexClient, CodexError

if TYPE_CHECKING:
    from collections.abc import Iterable

CODEX_PROVIDER = "codex"
SESSION_PREFIX = "codex_"
CODEX_AGENTS = ("plan", "build")
CODEX_SUBAGENT_SETTINGS = ("inherit", "all", "none")

_SESSION_ROUTE = re.compile(r"/api/session/([^/]+)(?:/(\w+)(?:/([^/]+)(?:/reply)?)?)?")
_PLAN_INSTRUCTIONS = (
    "You work read-only here: investigate and report, and do not try to change "
    "files or settings."
)
_READ_TIMEOUT_S = 60.0
# How long a look at the model list, which covers OpenCode's too, waits for Codex.
_LISTING_WAIT_S = 5.0
# Codex takes several seconds to delete a thread, and does one at a time.
_DELETE_TIMEOUT_S = 180.0
_DECISIONS = {"once": "accept", "always": "acceptForSession", "reject": "decline"}
_OUTCOMES = {
    "completed": "succeeded",
    "failed": "failed",
    "interrupted": "interrupted",
}
_TOOL_STATES = {
    "inProgress": "running",
    "completed": "completed",
    "failed": "error",
    "declined": "error",
    "interrupted": "error",
}
# Codex's error kinds in the words the controller's retry rules know.
_ERROR_TYPES = {
    "usageLimitExceeded": "provider.quota",
    "sessionBudgetExceeded": "provider.quota",
    "apiKeySpendLimitExceeded": "provider.quota",
    "projectSpendLimitExceeded": "provider.quota",
    "organizationSpendLimitExceeded": "provider.quota",
    "gatewaySpendLimitExceeded": "provider.quota",
    "rateLimitExceeded": "provider.rate-limit",
    "serverOverloaded": "provider.rate-limit",
    "flexUnavailable": "provider.rate-limit",
    "policyCapacityUnavailable": "provider.rate-limit",
    "modelNotFound": "provider.no-route",
    "unauthorized": "provider.auth",
    "contextWindowExceeded": "provider.context-exceeded",
    "badRequest": "provider.invalid-request",
}
_SERVER_ERRORS = frozenset(
    {
        "internalServerError",
        "httpConnectionFailed",
        "responseStreamConnectionFailed",
        "responseStreamDisconnected",
        "responseTooManyFailedAttempts",
    }
)
_BAD_GATEWAY = 502
# The address that replies and errors from here carry.
_HOST = "codex"
# Streamed text: the kind of item it belongs to, and where it is collected.
_DELTAS = {
    "item/agentMessage/delta": ("agentMessage", "text"),
    "item/reasoning/textDelta": ("reasoning", "thought"),
    "item/reasoning/summaryTextDelta": ("reasoning", "thought"),
}


class _NotFoundError(Exception):
    """There is no such session, prompt or approval."""


def is_codex_session(session_id: object) -> bool:
    """Whether a session ID names a Codex thread."""
    return isinstance(session_id, str) and session_id.startswith(SESSION_PREFIX)


def is_codex_refusal(exc: httpx.HTTPStatusError) -> bool:
    """Whether an error came from Codex, whose message can be shown."""
    return exc.request.url.host == _HOST


def is_codex_model(model: str) -> bool:
    """Whether a model ID names one of Codex's models."""
    return model.partition("/")[0] == CODEX_PROVIDER


def handles(path: str, body: dict[str, Any] | None, params: dict[str, str]) -> bool:
    """Whether a session request is for Codex rather than OpenCode."""
    if path == "/api/session":
        model = _dict((body or {}).get("model"))
        return model.get("providerID") == CODEX_PROVIDER or is_codex_session(
            params.get("parentID")
        )
    return path.startswith(f"/api/session/{SESSION_PREFIX}")


def _dict(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return cast("list[Any]", value) if isinstance(value, list) else []


def _now_ms() -> float:
    # Rounded up, as the controller does with the moment before a request.
    return float(math.ceil(time.time() * 1000))


def _time_id() -> str:
    """A new ID in the form of Codex's own, which sort by time."""
    stamp = f"{int(_now_ms()):012x}"
    tail = secrets.token_hex(9)
    return f"{stamp[:8]}-{stamp[8:]}-7{tail[:3]}-a{tail[3:6]}-{tail[6:]}"


def _turn_error(raw: object) -> dict[str, Any]:
    """Codex's error on a turn, in OpenCode's form."""
    error = _dict(raw)
    info = error.get("codexErrorInfo")
    details = _dict(info)
    kind = info if isinstance(info, str) else next(iter(details), "other")
    result: dict[str, Any] = {
        "type": _ERROR_TYPES.get(kind, f"codex.{kind}"),
        "message": str(error.get("message") or "Codex reported no reason"),
    }
    if kind in _SERVER_ERRORS:
        status = _dict(details.get(kind)).get("httpStatusCode")
        result["status"] = status if type(status) is int else _BAD_GATEWAY
    return result


@dataclass(slots=True)
class _Turn:
    """One turn of a thread, live or read back."""

    id: str
    started_ms: float
    status: str = "inProgress"
    ended_ms: float | None = None
    error: object = None
    prompts: list[dict[str, Any]] = field(default_factory=list)
    items: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.status == "inProgress"

    def end(
        self, status: str, error: object = None, at_ms: float | None = None
    ) -> None:
        self.status = status
        self.error = error
        # Later than every prompt in it, also where Codex counts whole seconds.
        latest = max([self.started_ms, *(item["created"] for item in self.prompts)])
        self.ended_ms = max(at_ms if at_ms is not None else _now_ms(), latest + 1)

    def observe(self, item: dict[str, Any], at_ms: float) -> None:
        """Take in an item, or a newer version of one."""
        item_id = str(item.get("id"))
        if item.get("type") != "userMessage":
            known = self.items.get(item_id, {})
            # Text that has streamed in stays until the finished item has it.
            kept = {key: known[key] for key in ("text", "thought") if known.get(key)}
            self.items[item_id] = {**kept, **{k: v for k, v in item.items() if v}}
            return
        prompt_id = str(item.get("clientId") or item_id)
        if all(known["id"] != prompt_id for known in self.prompts):
            text = "\n".join(
                str(part.get("text"))
                for part in map(_dict, _list(item.get("content")))
                if part.get("type") == "text"
            )
            self.prompts.append({"id": prompt_id, "created": at_ms, "text": text})

    def messages(self, model: dict[str, str]) -> list[dict[str, Any]]:
        """Describe the turn in session messages."""
        result: list[dict[str, Any]] = [
            {
                "id": item["id"],
                "type": "user",
                "time": {"created": item["created"]},
                "text": item["text"],
            }
            for item in self.prompts
        ]
        content: list[dict[str, Any]] = []
        for number, item in enumerate(self.items.values()):
            if item.get("type") == "contextCompaction":
                result.append(
                    {
                        "id": f"{self.id}-c{number:06d}",
                        "type": "compaction",
                        "status": "completed",
                        "model": model,
                        "time": {"created": self.started_ms},
                    }
                )
            elif part := _content_part(item, turn_active=self.active):
                if part["type"] == "text" and any(
                    earlier["type"] == "text" for earlier in content
                ):
                    part["text"] = f"\n\n{part['text']}"
                content.append(part)
        if content:
            result.append(
                {
                    "id": f"{self.id}-m",
                    "type": "assistant",
                    "time": {"created": self.started_ms},
                    "model": model,
                    "content": content,
                }
            )
        if not self.active:
            idle: dict[str, Any] = {
                "id": f"{self.id}-z",
                "type": "idle",
                "time": {"created": self.ended_ms},
                "outcome": _OUTCOMES.get(self.status, "interrupted"),
            }
            if self.status == "failed":
                idle["error"] = _turn_error(self.error)
            result.append(idle)
        return result


def _content_part(item: dict[str, Any], *, turn_active: bool) -> dict[str, Any] | None:
    """One item of a turn as part of an assistant message."""
    kind = str(item.get("type"))
    if kind in {"agentMessage", "plan"}:
        text = item.get("text")
        return {"type": "text", "text": text} if text else None
    if kind == "reasoning":
        text = item.get("thought") or "\n".join(
            str(part)
            for part in [*_list(item.get("summary")), *_list(item.get("content"))]
        )
        return {"type": "reasoning", "text": text} if text else None
    names = {
        "commandExecution": "shell",
        "fileChange": "edit",
        "collabAgentToolCall": "subagent",
        "webSearch": "websearch",
        "mcpToolCall": f"{item.get('server')}_{item.get('tool')}",
        "dynamicToolCall": str(item.get("tool")),
    }
    if kind not in names:
        return None
    state = _TOOL_STATES.get(str(item.get("status")), "completed")
    if state == "running" and not turn_active:
        state = "error"
    return {
        "type": "tool",
        "id": item.get("id"),
        "name": names[kind],
        "state": {"status": state},
    }


@dataclass(slots=True)
class _Thread:
    """What is known of one thread."""

    id: str
    directory: str = ""
    model: str = ""
    effort: str | None = None
    # The one with the fewest rights, until it is known.
    agent: str = "plan"
    subagents: str = "inherit"
    parent: str | None = None
    title: str = ""
    created_ms: float = field(default_factory=_now_ms)
    # Whether the running app-server has it open, and whether its past is here.
    loaded: bool = False
    known: bool = False
    turns: list[_Turn] = field(default_factory=list)
    children: list[str] = field(default_factory=list)
    queue: list[dict[str, Any]] = field(default_factory=list)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    # Being cancelled: no waiting prompt may start.
    held: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def active_turn(self) -> _Turn | None:
        return self.turns[-1] if self.turns and self.turns[-1].active else None

    def turn(self, turn_id: str) -> _Turn:
        """Find a turn, or add one that Codex has begun."""
        for turn in reversed(self.turns):
            if turn.id == turn_id:
                return turn
        turn = _Turn(turn_id, _now_ms())
        self.turns.append(turn)
        return turn

    def settings(self, mcp_servers: Iterable[str]) -> dict[str, Any]:
        """How Codex is to run this thread's agent, without ``mcp_servers``."""
        read_only = self.agent != "build"
        settings: dict[str, Any] = {
            "cwd": self.directory,
            "sandbox": "read-only" if read_only else "workspace-write",
            "approvalPolicy": "never" if read_only else "on-request",
        }
        config: dict[str, Any] = {
            "mcp_servers": {name: {"enabled": False} for name in mcp_servers},
            "features.apps": False,
            "features.plugins": False,
        }
        if self.model:
            settings["model"] = self.model
        if read_only:
            settings["developerInstructions"] = _PLAN_INSTRUCTIONS
        if self.subagents == "none":
            # The feature flag would take precedence over the setting.
            config["agents.enabled"] = False
            config["features.multi_agent_v2"] = False
        settings["config"] = config
        return settings

    def info(self) -> dict[str, Any]:
        """Describe the thread as a session."""
        times: dict[str, Any] = {"created": self.created_ms}
        outcome = None
        if self.turns:
            times["busy"] = self.turns[-1].started_ms
        if ended := [turn for turn in self.turns if not turn.active]:
            times["idle"] = ended[-1].ended_ms
            outcome = _OUTCOMES.get(ended[-1].status, "interrupted")
        info: dict[str, Any] = {
            "id": SESSION_PREFIX + self.id,
            "title": self.title,
            "location": {"directory": self.directory},
            "time": times,
            "model": self.model_ref(),
            "agent": self.agent,
        }
        if self.parent:
            info["parentID"] = SESSION_PREFIX + self.parent
        if outcome:
            info["outcome"] = outcome
        if self.usage is not None:
            counts = {
                key: int(value)
                for key, value in self.usage.items()
                if isinstance(value, (int, float))
            }
            cached = counts.get("cachedInputTokens", 0)
            written = counts.get("cacheWriteInputTokens", 0)
            reasoning = counts.get("reasoningOutputTokens", 0)
            info["cost"] = 0
            info["tokens"] = {
                "input": max(0, counts.get("inputTokens", 0) - cached - written),
                "output": max(0, counts.get("outputTokens", 0) - reasoning),
                "reasoning": reasoning,
                "cache": {"read": cached, "write": written},
            }
        return info

    def model_ref(self) -> dict[str, str]:
        reference = {"providerID": CODEX_PROVIDER, "id": self.model or "unknown"}
        if self.effort:
            reference["variant"] = self.effort
        return reference


class CodexBackend:
    """Answers the controller's session requests from Codex."""

    def __init__(self, binary: str = "codex") -> None:
        """Codex starts with the first request that needs it."""
        self.client = CodexClient(
            binary, self._notified, self._requested, self._stopped
        )
        self._threads: dict[str, _Thread] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        # Prompts reported as failed, whose turns must not go ahead after all.
        self._given_up: set[str] = set()
        self._listing: asyncio.Task[list[dict[str, Any]]] | None = None
        self._models: list[dict[str, Any]] = []
        self._default_efforts: dict[str, str] = {}

    # -- what the controller calls ----------------------------------------

    def adopt(
        self, session_id: str, *, directory: str, agent: str, model: str, subagents: str
    ) -> None:
        """Remember how a saved run's thread was set up; Codex does not tell."""
        thread = self._thread(session_id.removeprefix(SESSION_PREFIX))
        thread.directory, thread.agent = directory, agent
        thread.subagents = subagents
        name, _, effort = model.partition("/")[2].partition("#")
        thread.model, thread.effort = name, effort or None

    def active(self) -> dict[str, Any]:
        """Sessions with a turn in progress or about to start."""
        return {
            SESSION_PREFIX + thread.id: {}
            for thread in self._threads.values()
            if thread.active_turn is not None or thread.queue
        }

    def hold(self, session_id: str) -> None:
        """Start no waiting prompt of a session that is being cancelled."""
        self._thread(session_id.removeprefix(SESSION_PREFIX)).held = True

    async def models(self) -> list[dict[str, Any]]:
        """Codex's models in the form of OpenCode's model list.

        A slow Codex is waited for once, briefly; until it answers, the last
        known list has to do.
        """
        waiting = self._listing is not None and not self._listing.done()
        if self._listing is None or not waiting:
            self._listing = asyncio.create_task(self._list_models())
            self._listing.add_done_callback(_outcome)
        await asyncio.wait({self._listing}, timeout=0 if waiting else _LISTING_WAIT_S)
        if not self._listing.done():
            message = "Codex has not answered yet"
            error: BaseException | None = httpx.ReadTimeout(message)
        elif (error := _outcome(self._listing)) is None:
            self._models = self._listing.result()
        if error is not None and not self._models:
            raise error
        return self._models

    async def _list_models(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page = await self._read("model/list", {"cursor": cursor} if cursor else {})
            listed = [_dict(item) for item in _list(page.get("data"))]
            self._default_efforts.update(
                {
                    str(item.get("id")): str(item["defaultReasoningEffort"])
                    for item in listed
                    if item.get("defaultReasoningEffort")
                }
            )
            records.extend(
                {
                    "providerID": CODEX_PROVIDER,
                    "id": item.get("id"),
                    "name": item.get("displayName"),
                    "enabled": item.get("hidden") is not True,
                    "status": "active",
                    "variants": [
                        {"id": _dict(option).get("reasoningEffort")}
                        for option in _list(item.get("supportedReasoningEfforts"))
                    ],
                    "capabilities": {
                        "tools": True,
                        "input": _list(item.get("inputModalities")),
                    },
                }
                for item in listed
            )
            following = page.get("nextCursor")
            if not isinstance(following, str) or following == cursor:
                return records
            cursor = following

    async def rate_limits(self) -> dict[str, Any]:
        """What Codex says of the account's limits."""
        return await self._read("account/rateLimits/read", None)

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Answer one session request, raising what an HTTP client would."""
        request = httpx.Request(method, f"http://{_HOST}{path}")
        try:
            data = await self._route(method, path, body or {}, params or {})
        except _NotFoundError as exc:
            status, message = 404, f"Codex has no such thing: {exc}"
        except CodexError as exc:
            # Codex refused, so nothing has happened.
            status, message = 400, f"Codex refused: {exc.message}"
        else:
            return httpx.Response(200, json={"data": data}, request=request)
        raise httpx.HTTPStatusError(
            message, request=request, response=httpx.Response(status, request=request)
        )

    async def close(self) -> None:
        """Stop Codex and whatever is still being sent."""
        tasks: list[asyncio.Task[Any]] = [*self._tasks]
        if self._listing is not None:
            tasks.append(self._listing)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.close()

    # -- routes -----------------------------------------------------------

    async def _route(  # noqa: C901, PLR0911, PLR0912 - one line per route
        self, method: str, path: str, body: dict[str, Any], params: dict[str, str]
    ) -> object:
        if path == "/api/session":
            if method == "POST":
                return await self._create(body)
            return await self._children(params["parentID"])
        found = _SESSION_ROUTE.fullmatch(path)
        if found is None:
            raise _NotFoundError(path)
        session_id, part, item = found.groups()
        match method, part:
            case "DELETE", None:
                return await self._delete(session_id)
            case "GET", None:
                return (await self._known(session_id)).info()
            case "GET", "message":
                thread = await self._known(session_id)
                model = thread.model_ref()
                messages = [m for t in thread.turns for m in t.messages(model)]
                return messages[::-1]
            case "GET", "inbox":
                thread = await self._known(session_id)
                return [{"id": entry["id"], "type": "user"} for entry in thread.queue]
            case "DELETE", "inbox":
                return await self._withdraw(await self._known(session_id), item)
            case "GET", "permission":
                thread = await self._known(session_id)
                return [entry["shown"] for entry in thread.approvals.values()]
            case "POST", "permission":
                return await self._decide(session_id, str(item), body)
            case "GET", "form":
                return []
            case "POST", "model":
                thread = await self._known(session_id)
                model = _dict(body.get("model"))
                thread.model, thread.effort = model["id"], model.get("variant")
                return {}
            case "POST", "interrupt":
                return {"interrupted": await self._interrupt(session_id)}
            case "POST", "prompt":
                return await self._prompt(
                    await self._known(session_id), body["text"], body["delivery"]
                )
            case _:
                raise _NotFoundError(path)

    async def _children(self, session_id: str) -> list[dict[str, Any]]:
        parent = await self._known(session_id)
        children: list[dict[str, Any]] = []
        for child in parent.children:
            # Codex may have dropped one, which leaves nothing to look after.
            with contextlib.suppress(_NotFoundError):
                known = await self._known(child)
                if known.parent == parent.id:
                    children.append(known.info())
        return children

    async def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        model = _dict(body.get("model"))
        draft = _Thread(
            "",
            directory=str(_dict(body.get("location")).get("directory")),
            model=str(model.get("id")),
            effort=model.get("variant"),
            agent=str(body.get("agent")),
            subagents=str(body.get("subagents") or "inherit"),
            title=str(body.get("title") or ""),
            loaded=True,
            known=True,
        )
        started = await self.client.call(
            "thread/start", await self._settings(draft), vital=True
        )
        draft.id = str(_dict(started.get("thread"))["id"])
        self._threads[draft.id] = draft
        return draft.info()

    async def _delete(self, session_id: str) -> dict[str, Any]:
        thread = await self._known(session_id)
        if not thread.turns:
            # Codex saves a thread with its first turn; before that there is
            # nothing to delete.
            self._threads.pop(thread.id, None)
            return {}
        try:
            await self.client.call(
                "thread/delete", {"threadId": thread.id}, _DELETE_TIMEOUT_S
            )
        except CodexError as exc:
            if not _names_no_thread(exc):
                raise
        self._threads.pop(thread.id, None)
        for child_id in thread.children:
            # Codex deletes them as well; ask it again before believing so.
            if (child := self._threads.get(child_id)) is not None:
                child.known = child.loaded = False
        return {}

    async def _prompt(
        self, thread: _Thread, text: str, delivery: str
    ) -> dict[str, Any]:
        entry = {"id": f"msg_{_time_id()}", "created": _now_ms(), "text": text}
        async with thread.lock:
            thread.held = False
            turn = thread.active_turn
            if turn is None:
                await self._start_turn(thread, entry)
            elif delivery != "steer" or not await self._steer(thread, turn, entry):
                thread.queue.append(entry)
                if thread.active_turn is None:
                    # It ended meanwhile, before there was anything to follow.
                    self._run(self._start_queued(thread))
        return {"id": entry["id"], "type": "user", "timeCreated": entry["created"]}

    async def _steer(self, thread: _Thread, turn: _Turn, entry: dict[str, Any]) -> bool:
        """Add a prompt to a running turn; False when that turn takes none."""
        turn.prompts.append(entry)
        try:
            await self.client.call(
                "turn/steer",
                {
                    "threadId": thread.id,
                    "expectedTurnId": turn.id,
                    "clientUserMessageId": entry["id"],
                    "input": [{"type": "text", "text": entry["text"]}],
                },
                vital=True,
            )
        except CodexError:
            turn.prompts.remove(entry)
            return False
        except httpx.ConnectError:
            turn.prompts.remove(entry)
            raise
        except httpx.HTTPError:
            if turn.active:
                # Codex goes on, with or without the prompt.
                raise
            # It has stopped, and the turn has ended with the prompt in it.
            return True
        return True

    async def _start_turn(self, thread: _Thread, entry: dict[str, Any]) -> None:
        """Start a turn with a prompt; raises only if nothing has come of it."""
        if thread.effort is None and thread.model not in self._default_efforts:
            with contextlib.suppress(httpx.HTTPError, CodexError):
                await self.models()
        params: dict[str, Any] = {
            "threadId": thread.id,
            "clientUserMessageId": entry["id"],
            "input": [{"type": "text", "text": entry["text"]}],
        }
        if thread.model:
            params["model"] = thread.model
        # Codex keeps the last effort it was given, so one is always named.
        if effort := thread.effort or self._default_efforts.get(thread.model):
            params["effort"] = effort
        if not thread.loaded:
            await self._resume(thread)
        try:
            try:
                started = await self.client.call("turn/start", params, vital=True)
            except CodexError as exc:
                if not _names_no_thread(exc):
                    raise
                # Codex closes threads that nobody has used for a while.
                await self._resume(thread)
                started = await self.client.call("turn/start", params, vital=True)
        except httpx.ConnectError:
            raise
        except httpx.HTTPError as exc:
            # Nothing can come of the prompt if Codex has stopped, and nothing
            # may if it is only slow.
            if self.client.running:
                self._given_up.add(entry["id"])
            self._fail(thread, entry, str(exc))
            return
        turn = thread.turn(str(_dict(started.get("turn"))["id"]))
        turn.started_ms = entry["created"]
        turn.prompts = [
            entry,
            *(item for item in turn.prompts if item["id"] != entry["id"]),
        ]

    @staticmethod
    def _fail(thread: _Thread, entry: dict[str, Any], reason: str) -> None:
        """Show an accepted prompt that got no turn as one that failed."""
        prompts = [item["id"] for turn in thread.turns for item in turn.prompts]
        if entry["id"] in prompts:
            return
        turn = _Turn(_time_id(), entry["created"], prompts=[entry])
        turn.end("failed", {"message": f"the prompt was not started: {reason}"})
        thread.turns.append(turn)

    async def _settings(self, thread: _Thread) -> dict[str, Any]:
        """Return the thread's settings, for the configuration of its folder."""
        reply = await self._read(
            "config/read", {"cwd": thread.directory, "includeLayers": False}
        )
        config = reply.get("config")
        servers = _dict(config).get("mcp_servers", {})
        if not isinstance(config, dict) or not isinstance(servers, dict | None):
            # This must not pass for a configuration without servers.
            error = {"message": "Codex's configuration has an unknown form"}
            method = "config/read"
            raise CodexError(method, error)
        return thread.settings(cast("dict[str, Any]", servers or {}))

    async def _resume(self, thread: _Thread) -> None:
        try:
            await self.client.call(
                "thread/resume",
                {
                    "threadId": thread.id,
                    "excludeTurns": True,
                    **await self._settings(thread),
                },
                vital=True,
            )
        except httpx.HTTPError as exc:
            # Whatever happened, no prompt was sent.
            message = f"Codex could not open the thread: {exc}"
            raise httpx.ConnectError(message) from exc
        thread.loaded = True

    async def _start_queued(self, thread: _Thread) -> None:
        """Start the next waiting prompt once the turn before it has ended."""
        async with thread.lock:
            while thread.queue and thread.active_turn is None and not thread.held:
                # It stays in the queue until its turn exists: a thread with
                # neither would look finished.
                entry = thread.queue[0]
                try:
                    await self._start_turn(thread, entry)
                except (CodexError, httpx.HTTPError) as exc:
                    self._fail(thread, entry, str(exc))
                if entry in thread.queue:
                    thread.queue.remove(entry)

    @staticmethod
    async def _withdraw(thread: _Thread, prompt_id: str) -> dict[str, Any]:
        """Drop a waiting prompt, unless its turn has begun by now."""
        async with thread.lock:
            kept = [entry for entry in thread.queue if entry["id"] != prompt_id]
            if len(kept) == len(thread.queue):
                raise _NotFoundError(prompt_id)
            thread.queue = kept
        return {}

    async def _interrupt(self, session_id: str) -> bool:
        thread = await self._known(session_id)
        turn = thread.active_turn
        if turn is None:
            return False
        try:
            await self.client.call(
                "turn/interrupt",
                {"threadId": thread.id, "turnId": turn.id},
                vital=True,
            )
        except CodexError:
            if turn.active:
                raise
            return False
        return True

    async def _abandon(self, thread: _Thread, turn: _Turn) -> None:
        """Interrupt a turn that began after its prompt was given up."""
        with contextlib.suppress(CodexError, httpx.HTTPError):
            await self.client.call(
                "turn/interrupt", {"threadId": thread.id, "turnId": turn.id}
            )

    async def _decide(
        self, session_id: str, approval_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        thread = await self._known(session_id)
        entry = thread.approvals.pop(approval_id, None)
        if entry is None:
            raise _NotFoundError(approval_id)
        decision = _DECISIONS[str(body.get("decision"))]
        self.client.answer(entry["request"], {"decision": decision})
        return {}

    # -- threads ----------------------------------------------------------

    def _thread(self, thread_id: str) -> _Thread:
        return self._threads.setdefault(thread_id, _Thread(thread_id))

    async def _known(self, session_id: str) -> _Thread:
        """Return a thread with its past, read back from Codex if need be."""
        thread = self._thread(session_id.removeprefix(SESSION_PREFIX))
        if thread.known:
            return thread
        async with thread.lock:
            if not thread.known:
                try:
                    reply = await self._read(
                        "thread/read", {"threadId": thread.id, "includeTurns": True}
                    )
                except CodexError as exc:
                    if _names_no_thread(exc):
                        # What is known of it stays: Codex may have it again.
                        thread.turns.clear()
                        raise _NotFoundError(session_id) from exc
                    raise
                self._restore(thread, _dict(reply.get("thread")))
        return thread

    def _restore(self, thread: _Thread, saved: dict[str, Any]) -> None:
        thread.directory = thread.directory or str(saved.get("cwd") or "")
        thread.model = thread.model or str(saved.get("model") or "")
        if "parentThreadId" in saved:
            thread.parent = saved["parentThreadId"]
        thread.created_ms = float(saved.get("createdAt") or 0) * 1000
        live = {turn.id for turn in thread.turns}
        past: list[_Turn] = []
        for raw in map(_dict, _list(saved.get("turns"))):
            if raw.get("id") in live:
                continue
            started_ms = float(raw.get("startedAt") or 0) * 1000
            turn = _Turn(str(raw.get("id")), started_ms)
            for item in map(_dict, _list(raw.get("items"))):
                turn.observe(item, started_ms)
                self._observe_children(thread, item)
            # Codex was not running, so a turn still marked as in progress
            # was cut off.
            status = str(raw.get("status"))
            turn.end(
                "interrupted" if status == "inProgress" else status,
                raw.get("error"),
                float(raw.get("completedAt") or raw.get("startedAt") or 0) * 1000,
            )
            past.append(turn)
        thread.turns = [*past, *thread.turns]
        thread.known = True

    def _observe_children(self, thread: _Thread, item: dict[str, Any]) -> None:
        """Note the subagents an item says were started.

        Others name threads as well, such as a message to a sibling, to the
        parent or to a thread that has nothing to do with this one.
        """
        if item.get("kind") != "started" and item.get("tool") != "spawnAgent":
            return
        ids = [item.get("agentThreadId"), *_list(item.get("receiverThreadIds"))]
        for child_id in ids:
            if not isinstance(child_id, str) or child_id in {thread.id, thread.parent}:
                continue
            if child_id not in thread.children:
                thread.children.append(child_id)
                child = self._thread(child_id)
                child.parent = thread.id
                child.directory = child.directory or thread.directory
                child.agent = "subagent"
                child.model = child.model or str(item.get("model") or thread.model)
                # Its turns arrive here from the first on.
                child.known = child.loaded = thread.loaded

    # -- what Codex sends -------------------------------------------------

    def _notified(self, method: str, params: dict[str, Any]) -> None:
        thread_id = params.get("threadId")
        if not isinstance(thread_id, str):
            return
        thread = self._thread(thread_id)
        if method in _DELTAS:
            self._extend(thread, params, *_DELTAS[method])
            return
        now = _now_ms()
        turn_id = params.get("turnId") or _dict(params.get("turn")).get("id")
        match method:
            case "turn/started":
                thread.turn(str(turn_id))
            case "item/started" | "item/completed":
                self._observe_item(thread, str(turn_id), _dict(params.get("item")))
            case "turn/completed":
                raw = _dict(params.get("turn"))
                thread.turn(str(turn_id)).end(
                    str(raw.get("status")), raw.get("error"), now
                )
                thread.approvals.clear()
                if thread.queue:
                    self._run(self._start_queued(thread))
            case "thread/tokenUsage/updated":
                thread.usage = _dict(_dict(params.get("tokenUsage")).get("total"))
            case "serverRequest/resolved":
                thread.approvals = {
                    key: entry
                    for key, entry in thread.approvals.items()
                    if entry["request"] != params.get("requestId")
                }
            case "thread/closed":
                thread.loaded = False
            case _:
                pass

    def _observe_item(
        self, thread: _Thread, turn_id: str, item: dict[str, Any]
    ) -> None:
        turn = thread.turn(turn_id)
        turn.observe(item, _now_ms())
        self._observe_children(thread, item)
        prompt_id = str(item.get("clientId"))
        if turn.active and prompt_id in self._given_up:
            self._given_up.discard(prompt_id)
            self._run(self._abandon(thread, turn))

    @staticmethod
    def _extend(thread: _Thread, params: dict[str, Any], kind: str, key: str) -> None:
        items = thread.turn(str(params.get("turnId"))).items
        item = items.setdefault(
            str(params.get("itemId")), {"id": params.get("itemId"), "type": kind}
        )
        item[key] = f"{item.get(key) or ''}{params.get('delta') or ''}"

    def _requested(
        self, request_id: int | str, method: str, params: dict[str, Any]
    ) -> None:
        """Turn an approval into a pending permission, and decline the rest."""
        actions = {
            "item/commandExecution/requestApproval": "shell",
            "item/fileChange/requestApproval": "edit",
        }
        if method in actions:
            thread = self._thread(str(params.get("threadId")))
            approval_id = f"per_{_time_id()}"
            shown: dict[str, Any] = {
                "id": approval_id,
                "sessionID": SESSION_PREFIX + thread.id,
                "action": actions[method],
            }
            for key in (
                "command",
                "cwd",
                "reason",
                "grantRoot",
                "networkApprovalContext",
            ):
                if params.get(key):
                    shown[key] = params[key]
            changed = _dict(
                thread.turn(str(params.get("turnId"))).items.get(
                    str(params.get("itemId"))
                )
            ).get("changes")
            if changed:
                shown["files"] = [_dict(entry).get("path") for entry in _list(changed)]
            thread.approvals[approval_id] = {"request": request_id, "shown": shown}
        elif method == "item/permissions/requestApproval":
            self.client.answer(request_id, {"permissions": {}})
        elif method == "mcpServer/elicitation/request":
            self.client.answer(request_id, {"action": "decline"})
        elif method == "item/tool/requestUserInput":
            self.client.answer(request_id, {"answers": {}})
        else:
            self.client.refuse(request_id, f"{method} is not supported")

    def _stopped(self) -> None:
        """Codex has gone, and every turn it was running with it."""
        self._given_up.clear()
        for thread in self._threads.values():
            thread.loaded = False
            thread.approvals.clear()
            if (turn := thread.active_turn) is not None:
                turn.end("interrupted")
            for entry in thread.queue:
                self._fail(thread, entry, "Codex stopped")
            thread.queue.clear()

    # -- helpers ----------------------------------------------------------

    async def _read(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        return await self.client.call(method, params, _READ_TIMEOUT_S)

    def _run(self, work: Any) -> None:  # noqa: ANN401 - a coroutine
        task: asyncio.Task[None] = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logging.getLogger(__name__).error("Codex task failed", exc_info=exc)


def _outcome(task: asyncio.Task[Any]) -> BaseException | None:
    """Return what a finished task failed with, which also marks it as seen."""
    return asyncio.CancelledError() if task.cancelled() else task.exception()


def _names_no_thread(exc: CodexError) -> bool:
    """Whether Codex says that it has no such thread, or not open."""
    text = exc.message.casefold()
    return "thread" in text and any(
        phrase in text for phrase in ("not loaded", "not found", "no rollout found")
    )


def is_installed(binary: str) -> bool:
    """Whether ``binary`` can be started."""
    return shutil.which(binary) is not None or Path(binary).is_file()
