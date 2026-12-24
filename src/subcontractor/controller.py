"""Durable OpenCode session controller for the MCP facade (OpenCode v2 API)."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import difflib
import json
import logging
import math
import os
import random
import re
import shlex
import signal
import socket
import sqlite3
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, cast

import httpx

from subcontractor.child_agents import (
    ChildInfo,
    SubagentSetting,
    child_depths,
    child_summary,
    normalise_subagents,
    saved_child_info,
    saved_subagents,
    subagent_rules,
    subagents_payload,
)
from subcontractor.codex_backend import (
    CODEX_AGENTS,
    CODEX_PROVIDER,
    CODEX_SUBAGENT_SETTINGS,
    CodexBackend,
    handles,
    is_codex_model,
    is_codex_refusal,
    is_codex_session,
    is_installed,
)
from subcontractor.codex_client import CodexError
from subcontractor.model_policy import ModelPolicy, model_body, validate_model
from subcontractor.observability import (
    CapacityObservation,
    ChildObservation,
    Observation,
    OpenCodeProcessObservation,
    RunInspection,
    RunObservation,
    ServiceObservation,
)
from subcontractor.opencode_binary import INSTALL_HINT, last_words
from subcontractor.quota import (
    FREE_PROVIDER,
    QuotaUnavailableError,
    QuotaWindow,
    read_codex_quota,
    read_go_quota,
)
from subcontractor.run_titles import MAX_TASK_CHARS, run_title
from subcontractor.state_store import RunStore
from subcontractor.usage import Sums, UsageLedger, parse_session_usage, run_sums

if TYPE_CHECKING:
    from collections.abc import Iterable

    from subcontractor.profile_uses import ProfileUse

Delivery = Literal["steer", "queue", "interrupt"]
PromptDelivery = Literal["steer", "queue"]
WaitUntil = Literal["activity", "attention"]
RunPhase = Literal[
    "running",
    "completed",
    "needs_permission",
    "needs_input",
    "interrupted",
    "failed",
    "cancelled",
    "cancel_unconfirmed",
]

_PASSWORD_RE = re.compile(r"server password (\S+)")
_HTTP_NOT_FOUND = 404
_HTTP_BAD_REQUEST = 400
_HTTP_METHOD_NOT_ALLOWED = 405
_BACKGROUND_JOB_PATH = "/api/experimental/job"
_USAGE_LIMITS_PATH = "/api/experimental/usage/limits"
# OpenCode itself gives up on its Console after 15 seconds.
_USAGE_LIMITS_TIMEOUT_S = 20.0
_GO_QUOTA_TTL_S = 30.0
# A new backend can initialise its job registry on the first lookup.
_BACKGROUND_JOB_IO_TIMEOUT_S = 10.0
_MAX_BACKGROUND_JOBS = 512
_JOB_STATUSES = frozenset({"running", "completed", "error", "cancelled"})
_JOB_KINDS = frozenset({"shell", "subagent", "image", "video", "codemode"})
_JOB_HANDLE = re.compile(r"[A-Za-z0-9_-]{1,200}")
_TERMINAL_OUTCOMES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
_MESSAGE_PAGE_LIMIT = "200"
_MESSAGE_MAX_PAGES = 5
# An activity wait refreshes a quiet run at most this often, counting
# refreshes by the monitor and other waiters; each one re-reads the session's
# messages.
_ACTIVITY_POLL_S = 2.5
_ATTENTION_FALLBACK_POLL_S = 5.0
_POLL_REFRESH_TIMEOUT_S = 3.0
_POLL_IMMEDIATE_TIMEOUT_S = 1.0
_MONITOR_CONCURRENT_POLLS = 3
_MONITOR_REFRESH_TIMEOUT_S = 4.0
# Bounds for the concurrent-run limit an operator may set.
MAX_RUN_LIMIT = 500
_SERVICE_SETTINGS_KEY = "service"
# Which database this service's OpenCode keeps its sessions and sign-ins in:
# the one the desktop app and CLI use too, or one of its own beside it.
DATABASE_SHARED = "shared"
DATABASE_SEPARATE = "separate"
_DATABASES = frozenset({DATABASE_SHARED, DATABASE_SEPARATE})
# Relative, so OpenCode resolves it inside its data folder: a test that sets
# its own XDG_DATA_HOME stays away from this file.
_SEPARATE_DATABASE = "subcontractor.db"
_SHARED_DATABASE = "opencode.db"
# What a run's record names instead of a file when its session is in Codex.
_CODEX_DATABASE = "codex"
# Saved runs whose sessions are where a version without that setting would look
# are version 1. Others are version 2, which such a version skips: it would
# take "session not found" for a deletion, or forget which file they are in.
_RUN_SCHEMA_VERSIONS = frozenset({1, 2})
# Which model writes a run's compaction summaries: "session" (the run's own
# model), "opencode" (whatever OpenCode's configuration says) or a model ID.
COMPACTION_SESSION = "session"
_MAX_COMPACTION_IDS = 64
# Three compactions within this many assistant steps is a compaction loop:
# each pass freed too little of the context window to make progress.
_COMPACTION_LOOP_STEPS = 60
_COMPACTION_LOOP_COUNT = 3
# Headings of OpenCode's compaction summary template, and of the hand-over
# notes models write when they lose the thread after a compaction. A final
# reply made of these is a note to a successor, not the deliverable.
_TEMPLATE_HEADINGS = (
    "objective",
    "requirements",
    "decisions",
    "work state",
    "next move",
    "relevant files",
    "important context",
)
_HANDOFF_HEADINGS = (
    "what i did",
    "what i have done",
    "what is left",
    "what's left",
    "what remains",
    "what to do next",
    "remaining work",
)
# A heading is a short line of words, after markdown decoration is stripped.
_HEADING_WORDS = re.compile(r"[A-Za-z']+(?: [A-Za-z']+)*")
_MAX_HEADING_CHARS = 60
REPLY_FLAGS = {
    "empty_reply": (
        "The final reply has no text. The agent may have stopped after a "
        "compaction; ask it for its report with message_agent."
    ),
    "handoff_reply": (
        "The final reply reads like a hand-over note (what was done, what is "
        "left), not the requested result. Ask the agent to finish and deliver."
    ),
    "stalled": (
        "The run made no progress for a long time and automatic recovery did "
        "not revive it; interrupt it with message_agent or cancel it."
    ),
    "compaction_loop": (
        "The run compacted its history repeatedly within a few steps, so "
        "little context was freed each time. Either its first request was "
        "already large, for example because its profile loads many MCP tools "
        "(see mcp in create_profile), or a model with a small context window "
        "wrote the summaries (see compaction_model in configure_service)."
    ),
}
_MAX_ID_CHARS = 128
COMPACTION_OPENCODE = "opencode"
# OpenCode summarises a session's history with the compaction agent's model
# and fits the history into that model's window. A small-window compaction
# model therefore digests only part of a large-window session's history each
# time, and the session compacts again a few steps later. OpenCode falls back
# to the session's own model when the compaction model cannot be resolved,
# and its configuration cannot remove a model set elsewhere, so this
# deliberately unresolvable name selects each session's own model.
_SESSION_MODEL_SENTINEL = "opencode-subagents/session-model"
# Monitor polls a newly completed run still gets, for text that lands after
# the turn's end.
_COMPLETION_SETTLE_POLLS = 2
# Polls that may find a finished turn but fail to read its messages before
# the run completes anyway, with that warning.
_COMPLETION_READ_ATTEMPTS = 3
_PRUNE_INTERVAL_S = 3600.0
_PRUNE_BATCH_LIMIT = 20
_PRUNE_INSPECT_CONCURRENCY = 8
_PRUNE_OPENCODE_TIMEOUT_S = 60.0
# Codex needs several seconds for each session.
_PRUNE_CODEX_TIMEOUT_S = 240.0
_PRUNABLE_PHASES = frozenset({"completed", "failed", "cancelled", "interrupted"})
# Phases in which a run is still live: polled by the monitor, holding its
# concurrency slot and its profile.
_LIVE_PHASES = frozenset({"running", "needs_permission", "needs_input"})
_OCCUPYING_PHASES = _LIVE_PHASES | {"cancel_unconfirmed"}
_CONTROL_DRAIN_TIMEOUT_S = 5.0
_ADMISSION_RECONCILE_TIMEOUT_S = 1.5
_ADMISSION_RECONCILE_LIMIT = 2
_MAX_ACTIVITY = 500
_MAX_CHILDREN = 512
_SESSION_LIST_PAGE_LIMIT = 50
_MAX_CHILD_PAGES_PER_PARENT = 16
_CHILD_DISCOVERY_TTL_S = 2.0
# How far back a child's report is looked for, and how many tool calls shown.
_CHILD_OUTPUT_MESSAGES = 40
_CHILD_OUTPUT_TOOLS = 15
# Child permission and input-form queries share one concurrency limit and TTL.
_CHILD_PERMISSION_CONCURRENCY = 8
_CHILD_PERMISSION_TTL_S = 1.5
# A freshly started OpenCode instance serves /api/model at once but fills it
# provider by provider: empty, then some providers, then all, over two to four
# seconds. Re-read until every provider on the curated list is present.
_CATALOGUE_SETTLE_POLL_S = 0.25
# OpenCode loads its models and MCP servers only when it is first asked for them,
# and answers before it has them all. For this long after its first answer,
# something missing from such a list is asked for again.
_MODELS_PATH = "/api/model"
_MCP_PATH = "/api/mcp"
_LIST_SETTLE_S = {_MODELS_PATH: 15.0, _MCP_PATH: 8.0}
# Models that have come in are all there are once none was added for this long.
_CATALOGUE_STEADY_S = 4.0
_MAX_FREE_MODELS_NAMED = 3
# How much of OpenCode's output explains a start that failed.
_STARTUP_OUTPUT_LINES = 5
# An incomplete catalogue is reused only briefly, so a disconnected provider
# does not make every permission check wait for the settle deadline.
_CATALOGUE_INCOMPLETE_TTL_S = 5.0
_CANCEL_CONFIRM_RETRIES = 3
_MAX_SEEN_MESSAGES = 5000
_MAX_TRACKED_MESSAGE_PARTS = 150
_MAX_TOOL_STATES = 500
_MAX_RETAINED_OUTPUT_CHARS = 1_000_000
# A prompt POST waits while OpenCode boots services for the session's
# directory (MCP servers, plugins, shell recovery), which has taken over 20 s.
# OpenCode keeps going after the client gives up and still admits the prompt.
_PROMPT_TIMEOUT_S = 60.0
# How long an initial prompt with an unknown fate may stay invisible in its
# session before the run is reported as failed.
_INITIAL_PROMPT_ADMISSION_GRACE_S = 2 * _PROMPT_TIMEOUT_S
# Error prefix for a run whose session never received its task. Older rows
# used "initial prompt failed;" for any dispatch error, including ambiguous
# ones, and keep their profile reservation until an operator resolves them.
_PROMPT_NOT_ADMITTED = "initial prompt not admitted;"
# Input forms (OpenCode's question tool, MCP elicitation) are passed on to
# orchestrators within these bounds. Keys, option values and URLs are needed
# verbatim to answer, so an oversized one drops its field or option and marks
# the form truncated instead of being shortened.
_MAX_INPUT_FIELDS = 32
_MAX_INPUT_OPTIONS = 100
_MAX_INPUT_TEXT = 4000
_MAX_INPUT_KEY = 200
_MAX_INPUT_URL = 8192
_MAX_INPUT_CONDITIONS = 8
# Characters one form may spend in total, and forms shown per run.
_MAX_INPUT_FORM_CHARS = 64_000
_MAX_PENDING_INPUTS = 16
_INPUT_FIELD_TYPES = frozenset(
    {"string", "number", "integer", "boolean", "multiselect", "external"}
)
_INPUT_FIELD_TEXT = ("title", "description", "placeholder", "format", "pattern")
_INPUT_FIELD_FLAGS = ("required", "hidden", "custom")
_INPUT_FIELD_LIMITS = (
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minimum",
    "maximum",
)
# An input this service settled can still appear in a poll that was already
# fetching when the answer landed; it is ignored for this long.
_SETTLED_INPUT_MEMORY_S = 120.0
_HTTP_CONFLICT = 409
_HTTP_TOO_MANY_REQUESTS = 429
# Provider errors the MCP retries itself: a short rate limit or a server-side
# hiccup passes within seconds, and a run that ends on it only costs the
# orchestrator a manual resume. Quota, billing and authentication errors do
# not pass by waiting and are never retried.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 529})
_RETRYABLE_ERROR_TYPES = frozenset({"provider.rate-limit"})
# Not a provider error, but the same cure: the summariser's next attempt
# usually fits OpenCode's template.
_RETRYABLE_TURN_ERRORS = frozenset({"compaction.failed"})
# Errors that waiting will not cure but another model may: a used-up quota,
# which leaves the provider's free models usable, or a model the provider
# cannot route. These switch to a fallback at once.
_QUOTA_TYPE_MARKERS = ("go-limit", "quota", "billing", "credit")
_QUOTA_TEXT_MARKERS = (
    "insufficient_quota",
    "exceeded your current quota",
    "usage limit",
    "weekly limit",
    "monthly limit",
)
_ROUTE_TYPE_MARKERS = ("no-route",)
_ROUTE_TEXT_MARKERS = ("endpoint is unavailable",)
# Marks a provider's paid models, as "provider/#paid", among what a run has
# ruled out; no model ID has an empty name.
_PAID_MODELS = "#paid"
# Model switches one run may make in all, across failures.
MAX_FALLBACKS_PER_RUN = 2
# Models one run's own fallback chain may name.
_MAX_RUN_FALLBACKS = 8
_RETRYABLE_MESSAGES = ("failed to execute statement",)
# Error types and wording that mean "this will not clear by itself".
_NON_RETRYABLE_TYPE_MARKERS = (
    "go-limit",
    "quota",
    "billing",
    "credit",
    "balance",
    "payment",
    "auth",
    "forbidden",
    "permission",
    "context",
    "invalid",
)
_NON_RETRYABLE_TEXT_MARKERS = (
    "insufficient_quota",
    "exceeded your current quota",
    "billing",
    "usage limit",
    "weekly limit",
    "monthly limit",
)
# A session first read within this long of its creation has used nothing the
# ledger has not seen; an older one is a baseline (its past is not "now").
_USAGE_FRESH_SESSION_S = 120.0
_RETRY_MAX_ATTEMPTS = 5
# Waits between attempts when the provider names no retry-after (seconds).
_RETRY_BACKOFF_S: tuple[float, ...] = (5.0, 15.0, 45.0, 120.0, 120.0)
# A provider retry-after beyond this is not waited for.
_RETRY_MAX_DELAY_S = 300.0
# All waiting for one failing turn, retries added together.
_RETRY_TOTAL_WAIT_S = 600.0
_RETRY_JITTER_S = (0.2, 1.5)
_MAX_RETRY_HISTORY = 12
# A provider stream can stop sending without closing, leaving the turn busy
# for ever; interrupting and resending resumes it. Only this many times per
# run, after this many quiet minutes by default (0 turns it off).
_STALL_RECOVERY_LIMIT = 2
DEFAULT_STALL_MINUTES = 15
MAX_STALL_MINUTES = 240
_STALL_PROMPT = (
    "Your previous response stopped partway through, most likely a dropped "
    "connection to the model provider; nothing was rolled back. Continue the "
    "task from where you left off."
)
# Why a busy run may be making no progress:
# - frozen: OpenCode runs a turn, but nothing comes in.
# - dropped: OpenCode no longer runs the turn, though it never recorded an end.
#   Writing that end can fail with the turn (a locked database, say).
# - waiting: something is queued, or a job's result is due, but nothing runs
#   that could take it up.
_QuietCause = Literal["frozen", "dropped", "waiting"]
# How long a turn must look dropped, without a break, to count as dropped.
_DROPPED_TURN_S = 60.0
_DROPPED_TURN_PROMPT = (
    "OpenCode stopped your previous turn partway through because of an internal "
    "error; nothing was rolled back. A tool call that was in progress may not "
    "have finished, so check its effect before relying on it. Continue the task "
    "from where you left off."
)
_RETRY_CONTINUATION_PROMPT = (
    "Your previous request stopped on a temporary provider error; nothing was "
    "rolled back. Continue from where you stopped."
)


def _as_dict(value: Any) -> dict[str, Any]:  # noqa: ANN401
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:  # noqa: ANN401
    """Narrow a decoded JSON value to a list without Unknown element types."""
    return cast("list[Any]", value) if isinstance(value, list) else []


def _session_directory(session: dict[str, Any]) -> str | None:
    """Read the directory from current or older OpenCode session responses."""
    value = _as_dict(session.get("location")).get("directory", session.get("directory"))
    return value if isinstance(value, str) else None


def _model_details(info: dict[str, Any]) -> dict[str, Any]:
    """Copy only descriptive model metadata (never settings or headers)."""
    capabilities = _as_dict(info.get("capabilities"))
    limit = _as_dict(info.get("limit"))
    cost = _as_dict(next(iter(_as_list(info.get("cost"))), None))
    released = _as_dict(info.get("time")).get("released")
    details: dict[str, Any] = {
        "name": info.get("name") if isinstance(info.get("name"), str) else None,
        "family": info.get("family") if isinstance(info.get("family"), str) else None,
        "variants": sorted(cast("frozenset[str]", info.get("_variants", frozenset()))),
        "tools": capabilities.get("tools") is True,
        "input": [x for x in _as_list(capabilities.get("input")) if isinstance(x, str)],
        "context_tokens": limit.get("context")
        if isinstance(limit.get("context"), int)
        else None,
        "output_tokens": limit.get("output")
        if isinstance(limit.get("output"), int)
        else None,
        # OpenCode reports USD per million tokens; 0 can also mean a
        # subscription-billed or self-hosted provider, not necessarily free.
        "cost_per_mtok": {
            key: cost[key]
            for key in ("input", "output")
            if isinstance(cost.get(key), int | float)
        }
        or None,
        "released": time.strftime("%Y-%m-%d", time.gmtime(released / 1000))
        if isinstance(released, int | float) and released > 0
        else None,
    }
    return details


def _free_models(records: list[dict[str, Any]]) -> frozenset[str]:
    """Models priced at zero by a provider that prices others above it.

    A provider whose prices are all zero reports none (a self-hosted or
    subscription-billed one), so its zeros do not mean free. OpenCode's own
    provider is the exception: without an account it lists its free models only.
    """
    prices: dict[str, float] = {}
    for info in records:
        cost = _as_dict(next(iter(_as_list(info.get("cost"))), None))
        amounts = [cost.get(key) for key in ("input", "output")]
        if all(_finite_number(amount) for amount in amounts):
            prices[str(info["_model"])] = sum(cast("list[float]", amounts))
    charging = {model.partition("/")[0] for model, price in prices.items() if price > 0}
    charging.add(FREE_PROVIDER)
    return frozenset(
        model
        for model, price in prices.items()
        if price == 0 and model.partition("/")[0] in charging
    )


def _observable_state(run: RunState) -> tuple[object, ...]:
    """What a wait_agent caller can see change between two snapshots."""
    return (
        run.activity_base + len(run.activity),
        run.phase,
        run.error,
        run.warning,
        run.background_jobs_pending,
        tuple(sorted(run.pending_permissions)),
        # Question forms can gain their fields on a later poll.
        tuple((key, len(item)) for key, item in sorted(run.pending_inputs.items())),
        run.output_base + len(run.result),
        run.model,
        len(run.child_sessions),
        run.retry_due_at,
    )


_MAX_FAILURE_MESSAGE_CHARS = 500


@dataclass(frozen=True, slots=True)
class _TurnError:
    """The provider error recorded on a session's latest failed turn."""

    error: dict[str, Any]
    # ID of the message that carries the failure; stable across polls.
    message_id: str
    # Epoch seconds at which the failure was recorded.
    created_s: float | None

    @property
    def error_type(self) -> str | None:
        value = self.error.get("type")
        return value if isinstance(value, str) else None

    @property
    def status(self) -> int | None:
        value = self.error.get("status")
        return value if type(value) is int else None

    @property
    def retry_after_s(self) -> float | None:
        value = self.error.get("retryAfterMs")
        if _finite_number(value) and value > 0:
            return float(value) / 1000
        return None

    @property
    def label(self) -> str:
        """Short ``type, HTTP status`` tag for logs and attempt lists."""
        tags = [self.error_type] if self.error_type else []
        if self.status is not None:
            tags.append(f"HTTP {self.status}")
        return ", ".join(tags) or "provider error"

    @property
    def rate_limited(self) -> bool:
        return (
            self.error_type in _RETRYABLE_ERROR_TYPES
            or self.status == _HTTP_TOO_MANY_REQUESTS
        )

    def _mentions(self, types: tuple[str, ...], texts: tuple[str, ...]) -> bool:
        kind = (self.error_type or "").casefold()
        if any(marker in kind for marker in types):
            return True
        body = _as_dict(self.error.get("response")).get("body")
        text = " ".join(
            value.casefold()
            for value in (self.error.get("message"), body)
            if isinstance(value, str)
        )
        return any(marker in text for marker in texts)

    @property
    def quota_spent(self) -> bool:
        """Whether the provider's paid allowance is used up."""
        return self._mentions(_QUOTA_TYPE_MARKERS, _QUOTA_TEXT_MARKERS)

    @property
    def switchable(self) -> bool:
        """Whether another model may succeed where waiting will not."""
        return self.quota_spent or self.unroutable

    @property
    def unroutable(self) -> bool:
        """Whether no connected provider can take requests for this model."""
        return self._mentions(_ROUTE_TYPE_MARKERS, _ROUTE_TEXT_MARKERS)

    @property
    def transient(self) -> bool:
        """Whether waiting and trying again can plausibly succeed."""
        kind = (self.error_type or "").casefold()
        if any(marker in kind for marker in _NON_RETRYABLE_TYPE_MARKERS):
            return False
        body = _as_dict(self.error.get("response")).get("body")
        text = " ".join(
            value.casefold()
            for value in (self.error.get("message"), body)
            if isinstance(value, str)
        )
        if any(marker in text for marker in _NON_RETRYABLE_TEXT_MARKERS):
            return False
        return (
            self.error_type in _RETRYABLE_ERROR_TYPES
            or self.error_type in _RETRYABLE_TURN_ERRORS
            or self.status in _RETRYABLE_STATUSES
            or any(marker in text for marker in _RETRYABLE_MESSAGES)
        )


def _latest_turn_error(messages: list[dict[str, Any]]) -> _TurnError | None:
    """Find the provider error on the latest failed turn, if any.

    OpenCode stores e.g. ``{"type": "provider.go-limit", "status": 429,
    "message": ..., "retryAfterMs": ...}`` on the failed idle message, and
    on the assistant message that hit it.
    """
    error: dict[str, Any] = {}
    created: object = None
    message_id: object = None
    for message in reversed(messages):
        kind = message.get("type")
        if kind == "idle":
            if message.get("outcome") != "failed":
                return None
            message_id = message.get("id")
            error = _as_dict(message.get("error"))
            created = _as_dict(message.get("time")).get("created")
            if error:
                break
        elif kind == "assistant" and (candidate := _as_dict(message.get("error"))):
            error = candidate
            created = _as_dict(message.get("time")).get("completed") or created
            message_id = message_id or message.get("id")
            break
        elif kind == "user":
            break
    if not error:
        return None
    created_s = (
        float(created) / 1000
        if isinstance(created, int | float) and _finite_number(created)
        else None
    )
    identity = message_id if isinstance(message_id, str) else f"failed@{created_s}"
    return _TurnError(error, identity, created_s)


def _turn_failure(
    messages: list[dict[str, Any]], free_models: Iterable[str] = ()
) -> str | None:
    """Describe the provider error recorded on the latest failed turn.

    ``free_models`` are named as a way on when the model cannot be used. The
    raw provider ``response`` body is deliberately not copied: it can carry
    account URLs and identifiers.
    """
    failure = _latest_turn_error(messages)
    if failure is None:
        return None
    error = failure.error
    text = error.get("message")
    detail = text.strip() if isinstance(text, str) and text.strip() else "turn failed"
    tags = [failure.error_type] if failure.error_type else []
    if failure.status is not None:
        tags.append(f"HTTP {failure.status}")
    parts = [
        f"{detail[:_MAX_FAILURE_MESSAGE_CHARS]}"
        + (f" [{', '.join(tags)}]" if tags else "")
    ]
    if failure.retry_after_s is not None and failure.created_s is not None:
        # Round up to the second: a short retry-after must not read as minutes.
        retry_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(math.ceil(failure.created_s + failure.retry_after_s)),
        )
        parts.append(f"Provider allows a retry after {retry_at}.")
    if failure.unroutable:
        # Waiting does not connect a provider.
        free = sorted(free_models)[:_MAX_FREE_MODELS_NAMED]
        parts.append(
            "To continue, pick another model"
            + (f" (free ones: {', '.join(free)})" if free else " (find_models)")
            + ", call switch_agent_model and resend with message_agent. If it is "
            "the default model that cannot be used, change it with "
            "configure_models(default_model=...)."
        )
    else:
        parts.append(
            "To continue now, pick another model (find_models), call "
            "switch_agent_model and resend with message_agent; or wait and resend."
        )
    return " ".join(parts)


_SEARCH_SEPARATORS = re.compile(r"[\s/_:#-]+")


def _search_text(value: str) -> str:
    """Normalise IDs and display names so "Sonnet 5.5" matches "sonnet-5-5"."""
    return _SEARCH_SEPARATORS.sub(" ", value.casefold()).strip()


def _token_matches(token: str, haystack: str) -> bool:
    return token in haystack or ("." in token and token.replace(".", " ") in haystack)


def _model_haystack(entry: dict[str, Any]) -> tuple[str, str]:
    """Return normalised (model ID, ID + name + family) search text."""
    model_text = _search_text(str(entry["model"]))
    return model_text, " ".join(
        [
            model_text,
            _search_text(str(entry.get("name") or "")),
            _search_text(str(entry.get("family") or "")),
        ]
    )


def _rank_model(entry: dict[str, Any], tokens: list[str]) -> tuple[Any, ...] | None:
    """Score a catalogue entry; None when any query word is missing."""
    model = str(entry["model"])
    model_text, haystack = _model_haystack(entry)
    if not all(_token_matches(token, haystack) for token in tokens):
        return None
    words = set(haystack.split())
    joined = " ".join(tokens)
    return (
        int(joined in {model_text, _search_text(model.partition("/")[2])}),
        int(all(_token_matches(token, model_text) for token in tokens)),
        sum(token in words for token in tokens),
        int(bool(entry.get("allowlisted"))),
        int(entry.get("status") == "active"),
        str(entry.get("released") or ""),
        -len(model),
    )


def _similar_models(
    entries: list[dict[str, Any]], tokens: list[str], limit: int = 5
) -> list[str]:
    """Suggest IDs for a misspelt query (e.g. "kimmi" -> kimi models)."""
    scored: list[tuple[float, str]] = []
    for entry in entries:
        words = _model_haystack(entry)[1].split()
        ratio = sum(
            max(difflib.SequenceMatcher(None, token, word).ratio() for word in words)
            for token in tokens
        ) / len(tokens)
        if ratio >= 0.7:  # noqa: PLR2004 - empirically separates typos from noise
            scored.append((ratio, str(entry["model"])))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [model for _, model in scored[:limit]]


def _assistant_text_from_messages(messages: list[dict[str, Any]]) -> str:  # pyright: ignore[reportUnusedFunction]
    """Join assistant text parts from chronological v2 session messages."""
    blocks: list[str] = []
    for message in messages:
        if message.get("type") != "assistant":
            continue
        chunks: list[str] = []
        for raw_part in _as_list(message.get("content")):
            part = _as_dict(raw_part)
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                text = part["text"]
                if text.strip():
                    chunks.append(text)
        if chunks:
            blocks.append("".join(chunks).strip())
    return "\n\n".join(blocks).strip()


def _tool_events_from_message(message: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    """Extract tool activity entries from one v2 assistant message."""
    body = _as_dict(message)
    events: list[dict[str, Any]] = []
    for raw_part in _as_list(body.get("content")):
        part = _as_dict(raw_part)
        if part.get("type") != "tool":
            continue
        state = _as_dict(part.get("state"))
        events.append(
            {
                "tool": part.get("name"),
                "status": state.get("status"),
                "call_id": part.get("id"),
            }
        )
    return events


def _signal_group(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    """Signal the backend's process group: the backend and what it started."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, sig)


def _paragraph_break(text: str) -> str:
    """Newlines that put a new message's text in its own paragraph."""
    if not text:
        return ""
    trailing = len(text) - len(text.rstrip("\n"))
    return "\n" * max(0, 2 - trailing)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _describe_error(exc: BaseException) -> str:
    """Name an exception even when its message is empty, as httpx timeouts are."""
    if isinstance(exc, httpx.HTTPStatusError):
        if is_codex_refusal(exc):
            return str(exc)
        return f"HTTPStatusError: HTTP {exc.response.status_code}"
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _prompt_never_admitted(exc: Exception) -> bool:
    """Whether a failed prompt POST proves OpenCode did not admit the prompt."""
    if isinstance(
        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, RuntimeError)
    ):
        # Nothing was sent: no connection, or the backend could not be started.
        return True
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.is_client_error


def _unconfirmed_prompt_warning(reason: str) -> str:
    return (
        f"initial prompt unconfirmed ({reason}); waiting up to "
        f"{_INITIAL_PROMPT_ADMISSION_GRACE_S:.0f} s for OpenCode to admit it"
    )


def _opencode_database(setting: str) -> str:
    """The file OpenCode opens under ``setting``, which identifies a database.

    ``OPENCODE_DB`` in the service's environment decides under either setting.
    A relative name is resolved in OpenCode's data folder, as OpenCode does.
    """
    return _database_file(
        os.environ.get("OPENCODE_DB")
        or (_SEPARATE_DATABASE if setting == DATABASE_SEPARATE else _SHARED_DATABASE)
    )


def _database_file(name: str) -> str:
    if name == ":memory:":
        return name
    data = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return os.path.realpath(Path(data) / "opencode" / name)


def _backend_environment(
    config: dict[str, Any] | None = None, database: str = DATABASE_SHARED
) -> tuple[dict[str, str], bool]:
    """Return this process's environment without the MCP's own settings.

    Agents run inside ``opencode serve`` and inherit its environment. They
    have no use for this service's state database, allowlist or limits, and
    must not learn where the run database lives. ``config`` is merged into
    ``OPENCODE_CONFIG_CONTENT``, which OpenCode layers over the user's own
    configuration for this server only. The flag says whether ``config`` was
    applied: an existing value that is not a JSON object is left alone.
    A ``separate`` database is named in ``OPENCODE_DB``, unless the operator
    already set one.
    """
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OPENCODE_SUBAGENTS_")
    }
    if database == DATABASE_SEPARATE:
        environment.setdefault("OPENCODE_DB", _SEPARATE_DATABASE)
    if not config:
        return environment, True
    existing: object = {}
    raw = environment.get("OPENCODE_CONFIG_CONTENT", "")
    if raw.strip():
        try:
            existing = json.loads(raw)
        except ValueError:
            existing = None
    if not isinstance(existing, dict):
        logging.getLogger(__name__).warning(
            "OPENCODE_CONFIG_CONTENT is not a JSON object; leaving it as it is"
        )
        return environment, False
    merged = _deep_merge(cast("dict[str, Any]", existing), config)
    environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(merged)
    return environment, True


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Merge ``extra`` into a copy of ``base``; nested objects merge too."""
    merged = dict(base)
    for key, value in extra.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(
                cast("dict[str, Any]", current), cast("dict[str, Any]", value)
            )
        else:
            merged[key] = value
    return merged


def _finite_number(value: object) -> TypeGuard[int | float]:
    """A JSON number that fits a float; huge integers would overflow."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _json_scalar(value: object) -> bool:
    """Whether ``value`` is a JSON string, finite number or boolean."""
    return isinstance(value, bool | str) or _finite_number(value)


def _input_limit(value: object) -> bool:
    """Numeric bounds, which OpenCode may also encode as "Infinity" strings."""
    return _finite_number(value) or (
        isinstance(value, str) and value in {"Infinity", "-Infinity"}
    )


class _InputBudget:
    """Characters one form may still spend; running out truncates the form.

    Fields arrive from MCP servers as well as from OpenCode, so a form is
    bounded as a whole and not only per item.
    """

    __slots__ = ("left", "truncated")

    def __init__(self, size: int) -> None:
        self.left = size
        self.truncated = False

    def text(self, value: object) -> str | None:
        """Descriptive text, shortened to fit the item cap and the budget."""
        if not isinstance(value, str):
            return None
        allowed = max(0, min(_MAX_INPUT_TEXT, self.left))
        if len(value) > allowed:
            self.truncated = True
            value = value[:allowed]
        self.left -= len(value)
        return value

    def whole(self, value: str, limit: int) -> bool:
        """Spend on text needed verbatim, or report that it does not fit."""
        if len(value) > limit or len(value) > self.left:
            self.truncated = True
            return False
        self.left -= len(value)
        return True


def _input_options(raw: object, budget: _InputBudget) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    for item in _as_list(raw):
        option = _as_dict(item)
        value = option.get("value")
        if len(options) == _MAX_INPUT_OPTIONS:
            budget.truncated = True
            break
        if not isinstance(value, str) or not budget.whole(value, _MAX_INPUT_TEXT):
            budget.truncated = True
            continue
        label = budget.text(option.get("label"))
        entry = {"value": value, "label": label or value}
        description = budget.text(option.get("description"))
        if description:
            entry["description"] = description
        options.append(entry)
    return options


def _input_conditions(raw: object) -> list[dict[str, Any]]:
    conditions: list[dict[str, Any]] = []
    for raw_item in _as_list(raw)[:_MAX_INPUT_CONDITIONS]:
        item = _as_dict(raw_item)
        key, op, value = item.get("key"), item.get("op"), item.get("value")
        if (
            isinstance(key, str)
            and len(key) <= _MAX_INPUT_KEY
            and isinstance(op, str)
            and op in {"eq", "neq"}
            and _json_scalar(value)
            and not (isinstance(value, str) and len(value) > _MAX_INPUT_KEY)
        ):
            conditions.append({"key": key, "op": op, "value": value})
    return conditions


def _input_field(raw: object, budget: _InputBudget) -> dict[str, Any] | None:
    """Copy the known parts of one OpenCode form field, or None to drop it."""
    source = _as_dict(raw)
    key = source.get("key")
    field_type = source.get("type")
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(field_type, str)
        or field_type not in _INPUT_FIELD_TYPES
        or not budget.whole(key, _MAX_INPUT_KEY)
    ):
        budget.truncated = True
        return None
    entry: dict[str, Any] = {"key": key, "type": field_type}
    if field_type == "external":
        url = source.get("url")
        if not isinstance(url, str) or not budget.whole(url, _MAX_INPUT_URL):
            budget.truncated = True
            return None
        entry["url"] = url
    for name in _INPUT_FIELD_TEXT:
        text = budget.text(source.get(name))
        if text is not None:
            entry[name] = text
    for name in _INPUT_FIELD_FLAGS:
        if isinstance(source.get(name), bool):
            entry[name] = source[name]
    for name in _INPUT_FIELD_LIMITS:
        if _input_limit(source.get(name)):
            entry[name] = source[name]
    if "options" in source:
        entry["options"] = _input_options(source.get("options"), budget)
    default = source.get("default")
    if isinstance(default, str):
        text = budget.text(default)
        if text == default:
            entry["default"] = default
    elif _json_scalar(default):
        entry["default"] = default
    elif isinstance(default, list):
        items = cast("list[object]", default)[:_MAX_INPUT_OPTIONS]
        if all(
            isinstance(item, str) and budget.whole(item, _MAX_INPUT_TEXT)
            for item in items
        ):
            entry["default"] = items
    conditions = _input_conditions(source.get("when"))
    if conditions:
        entry["when"] = conditions
    return entry


def _pending_input(raw: object, session_id: str) -> dict[str, Any] | None:
    """Describe one pending OpenCode form for orchestrators and operators.

    ``session_id`` is the session whose form list held it, root or child.
    Total over any JSON: a malformed part is dropped, never raised.
    """
    form = _as_dict(raw)
    form_id = form.get("id")
    if not isinstance(form_id, str) or not form_id or len(form_id) > _MAX_INPUT_KEY:
        return None
    budget = _InputBudget(_MAX_INPUT_FORM_CHARS)
    metadata = _as_dict(form.get("metadata"))
    kind = metadata.get("kind")
    entry: dict[str, Any] = {
        "id": form_id,
        "session_id": session_id,
        "kind": kind[:64] if isinstance(kind, str) and kind else "form",
        "title": budget.text(form.get("title")) or "",
    }
    for name in ("server", "message"):
        text = budget.text(metadata.get(name))
        if text:
            entry[name] = text
    fields: list[dict[str, Any]] = []
    for raw_field in _as_list(form.get("fields")):
        if len(fields) == _MAX_INPUT_FIELDS:
            budget.truncated = True
            break
        field_entry = _input_field(raw_field, budget)
        if field_entry is not None:
            fields.append(field_entry)
    entry["fields"] = fields
    if budget.truncated:
        entry["truncated"] = True
    return entry


def _opencode_error(response: httpx.Response) -> tuple[str | None, str | None]:
    """Return OpenCode's error tag and message from an encoded error body."""
    try:
        body = _as_dict(response.json())
    except ValueError:
        return None, None
    tag = body.get("_tag")
    message = body.get("message")
    return (
        tag if isinstance(tag, str) else None,
        message[:500] if isinstance(message, str) else None,
    )


def _answer_problem(pending: dict[str, Any], answers: dict[str, Any]) -> str | None:
    """Refuse answers that name fields the pending form does not have."""
    fields = pending.get("fields")
    if not isinstance(fields, list):
        return (
            "the details of this input request are not known yet (the service "
            "restarted); wait for the next refresh, or dismiss it"
        )
    if pending.get("truncated"):
        # Some fields were not passed on; let OpenCode judge the keys.
        return None
    known = [
        str(item.get("key"))
        for item in cast("list[dict[str, Any]]", fields)
        if isinstance(item.get("key"), str)
    ]
    unknown = sorted(set(answers) - set(known))
    if unknown:
        return (
            f"unknown field {', '.join(unknown)}; this form has "
            f"{', '.join(known) or 'no fields'}"
        )
    return None


_VALID_RUN_PHASES = {
    "running",
    "completed",
    "needs_permission",
    "needs_input",
    "interrupted",
    "failed",
    "cancelled",
    "cancel_unconfirmed",
}


def _validate_saved_run(payload: dict[str, Any]) -> None:
    """Reject malformed snapshots before constructing a recoverable RunState."""
    if not all(
        isinstance(payload.get(key), str) and payload[key]
        for key in ("run_id", "session_id", "directory", "agent")
    ):
        message = "stored run is missing required string fields"
        raise ValueError(message)
    schema_version = payload.get("schema_version", 1)
    if type(schema_version) is not int or schema_version not in _RUN_SCHEMA_VERSIONS:
        message = "unsupported saved run schema_version"
        raise ValueError(message)
    cancelled_intent = payload.get("cancel_requested", False)
    if not isinstance(cancelled_intent, bool):
        message = "stored cancellation intent must be a boolean"
        raise ValueError(message)
    phase = payload.get("phase", "interrupted")
    if not isinstance(phase, str) or phase not in _VALID_RUN_PHASES:
        message = "stored run phase is unknown"
        raise ValueError(message)
    created = payload.get("created_at", 0.0)
    if (
        isinstance(created, bool)
        or not isinstance(created, (int, float))
        or not math.isfinite(created)
        or created < 0
    ):
        message = "stored run creation timestamp is invalid"
        raise ValueError(message)
    for key in ("activity_base", "output_base"):
        value = payload.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            message = f"stored run {key} must be a nonnegative integer"
            raise ValueError(message)
    for key in (
        "error",
        "warning",
        "last_output_message_id",
        "initial_prompt_unconfirmed",
    ):
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            message = f"stored run {key} must be a string or null"
            raise ValueError(message)
    if not isinstance(payload.get("result", ""), str):
        message = "stored run result must be text"
        raise ValueError(message)
    saved_model = payload.get("model")
    if saved_model is not None and not isinstance(saved_model, str):
        message = "stored run model must be a string or null"
        raise ValueError(message)
    for key in ("children", "seen_message_ids"):
        values = payload.get(key, [])
        if not isinstance(values, list) or not all(
            isinstance(item, str) for item in cast("list[Any]", values)
        ):
            message = f"stored run {key} must contain only strings"
            raise ValueError(message)
    activity = payload.get("activity", [])
    if not isinstance(activity, list) or not all(
        isinstance(item, dict) for item in cast("list[Any]", activity)
    ):
        message = "stored run activity must be a list of objects"
        raise ValueError(message)
    for key in ("assistant_texts", "tool_states"):
        values: object = payload.get(key) or {}
        if not isinstance(values, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in cast("dict[Any, Any]", values).items()
        ):
            message = f"stored run {key} must map strings to strings"
            raise ValueError(message)
    for key, label in (
        ("pending_permissions", "permissions"),
        ("pending_inputs", "inputs"),
    ):
        pending: object = payload.get(key) or {}
        if not isinstance(pending, dict) or not all(
            isinstance(k, str) and isinstance(v, dict)
            for k, v in cast("dict[Any, Any]", pending).items()
        ):
            message = f"stored run pending {label} must be an object map"
            raise ValueError(message)


def _saved_usage_sessions(payload: dict[str, Any]) -> dict[str, list[Any]]:
    """Read the saved usage readings, dropping any malformed entry."""
    saved = payload.get("usage_sessions")
    if not isinstance(saved, dict):
        return {}
    readings: dict[str, list[Any]] = {}
    for key, value in cast("dict[Any, Any]", saved).items():
        if (
            isinstance(key, str)
            and isinstance(value, list)
            and len(cast("list[Any]", value)) == 7  # noqa: PLR2004
            and all(_finite_number(item) for item in cast("list[Any]", value)[1:])
        ):
            readings[key] = cast("list[Any]", value)
    return readings


def _model_ref(raw: object) -> str | None:
    """Render OpenCode's ``{providerID, id, variant}`` as ``provider/id#variant``."""
    entry = _as_dict(raw)
    provider, model_id = entry.get("providerID"), entry.get("id")
    if not isinstance(provider, str) or not isinstance(model_id, str):
        return None
    variant = entry.get("variant")
    base = f"{provider}/{model_id}"
    if isinstance(variant, str) and variant and variant != "default":
        return f"{base}#{variant}"
    return base


def _compacting(messages: list[dict[str, Any]]) -> bool:
    """Whether one of the newest messages is a compaction still in progress."""
    return any(
        item.get("type") == "compaction"
        and item.get("status") not in {"completed", "failed"}
        for item in messages[-3:]
    )


def _progress_signature(messages: list[dict[str, Any]]) -> tuple[object, ...]:
    """Summarise the newest message so any growth, reasoning included, shows."""
    if not messages:
        return ()
    newest = messages[-1]
    parts = _as_list(newest.get("content"))
    size = 0
    for raw_part in parts:
        text = _as_dict(raw_part).get("text")
        if isinstance(text, str):
            size += len(text)
    return (len(messages), newest.get("id"), newest.get("type"), len(parts), size)


def _quiet_seconds(run: RunState) -> float:
    """Seconds since the run last recorded activity or showed progress."""
    last = run.activity[-1].get("at") if run.activity else run.created_at
    recorded = float(last) if _finite_number(last) else run.created_at
    return time.time() - max(recorded, run.last_progress_at)


def _latest_tool_running(tool_states: dict[str, str]) -> bool:
    """Whether a tool of the newest assistant message is still executing."""
    if not tool_states:
        return False
    newest = max(key.partition(":")[0] for key in tool_states)
    return any(
        state == "running"
        for key, state in tool_states.items()
        if key.partition(":")[0] == newest
    )


def _run_flags(run: RunState) -> list[str]:
    """Problems worth a caller's attention that the run's status does not show."""
    flags: list[str] = []
    if run.stalled and run.phase in _LIVE_PHASES:
        flags.append("stalled")
    if run.compaction_loop:
        flags.append("compaction_loop")
    if run.reply_flag is not None and run.phase == "completed":
        flags.append(run.reply_flag)
    return flags


def _final_reply(messages: list[dict[str, Any]]) -> str | None:
    """The text of the last assistant message after the latest user message.

    Earlier assistant messages in the turn are narration between tool calls;
    the last one is the answer, so narration before an empty last message does
    not count. ``""`` when the turn ended without text, None when no turn has
    ended.
    """
    last_user = max(
        (index for index, item in enumerate(messages) if item.get("type") == "user"),
        default=-1,
    )
    tail = messages[last_user + 1 :]
    if not any(item.get("type") == "idle" for item in tail):
        return None
    reply = ""
    for item in tail:
        if item.get("type") != "assistant":
            continue
        parts: list[str] = []
        for raw_part in _as_list(item.get("content")):
            part = _as_dict(raw_part)
            text = part.get("text")
            if part.get("type") == "text" and isinstance(text, str):
                parts.append(text)
        reply = "".join(parts)
    return reply


def _heading_text(line: str) -> str | None:
    """The lower-cased words of a heading-like line, or None.

    Accepts ``## Objective``, ``**What I did:**``, ``__Next move__`` and bare
    ``What remains:``. String stripping and one linear pattern keep this cheap
    on any input.
    """
    text = line.strip()
    if len(text) > _MAX_HEADING_CHARS:
        return None
    text = text.lstrip("#").strip()
    for _ in range(2):
        text = text.strip("*_").strip().rstrip(":").strip()
    text = " ".join(text.split())
    if not 3 <= len(text) <= 40 or not _HEADING_WORDS.fullmatch(text):  # noqa: PLR2004
        return None
    return text.lower()


def _reply_flag(reply: str | None, *, compacted: bool) -> str | None:
    """Classify a finished turn's reply: empty, a hand-over note, or fine.

    Hand-over notes followed compactions; without one, the same headings are
    more likely an ordinary report, so they are not flagged.
    """
    if reply is None:
        return None
    if not reply.strip():
        return "empty_reply"
    if not compacted:
        return None
    headings: set[str] = set()
    for line in reply.splitlines():
        heading = _heading_text(line)
        if heading is not None:
            headings.add(heading)
    template = sum(heading in headings for heading in _TEMPLATE_HEADINGS)
    handoff = sum(heading in headings for heading in _HANDOFF_HEADINGS)
    if template >= 3 or handoff >= 2:  # noqa: PLR2004 - documented thresholds
        return "handoff_reply"
    return None


def _saved_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _saved_flag(value: object) -> str | None:
    return value if isinstance(value, str) and value in REPLY_FLAGS else None


def _saved_steps(value: object) -> list[int]:
    items = cast("list[object]", value) if isinstance(value, list) else []
    return [item for item in items if type(item) is int and item >= 0][-8:]


def _saved_ids(value: object) -> set[str]:
    """Saved identifiers, ignoring anything that is not a short string."""
    items = cast("list[object]", value) if isinstance(value, list) else []
    return {
        item
        for item in items[-_MAX_COMPACTION_IDS:]
        if isinstance(item, str) and len(item) <= _MAX_ID_CHARS
    }


def _prune_limit_s(run: RunState) -> float:
    """How long deleting a run's sessions may take."""
    if is_codex_session(run.session_id):
        return _PRUNE_CODEX_TIMEOUT_S
    return _PRUNE_OPENCODE_TIMEOUT_S


def _certainly_not_applied(exc: ValueError | httpx.HTTPError) -> bool:
    """Whether a failed request to OpenCode provably changed nothing there.

    True for a local refusal, a connection never made and a 4xx answer; a
    timeout or a 5xx leaves it open.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.is_client_error
    return isinstance(
        exc,
        ValueError | httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout,
    )


def _saved_models(value: object) -> tuple[str, ...] | None:
    """A saved per-run fallback chain.

    None (follow the service) when there is none; a damaged one becomes no
    fallback at all, the cautious reading of a run that had its own chain.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        return ()
    models: list[str] = []
    for item in cast("list[object]", value):
        if not isinstance(item, str):
            return ()
        try:
            models.append(validate_model(item))
        except ValueError:
            return ()
    return tuple(models)


def _message_created_ms(message: dict[str, Any]) -> float | None:
    created = _as_dict(message.get("time")).get("created")
    return float(created) if _finite_number(created) else None


def _saved_time(value: object) -> float:
    return float(value) if _finite_number(value) and value > 0 else 0.0


def _saved_count(value: object) -> int:
    """A saved non-negative count, or 0 when malformed."""
    return value if type(value) is int and value >= 0 else 0


def _saved_retry_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Read the retry fields of a saved run, ignoring malformed values."""
    due = payload.get("retry_due_at")
    waited = payload.get("retry_waited_s")
    attempts = payload.get("retry_attempts")
    history = payload.get("retry_history")
    failure_id = payload.get("retry_failure_id")
    kind = payload.get("retry_kind")
    reason = payload.get("retry_reason")
    return {
        "retry_due_at": float(due) if _finite_number(due) else None,
        "retry_kind": kind if kind in {"retry", "fallback"} else None,
        "retry_reason": reason if isinstance(reason, str) else None,
        "retry_attempts": attempts if type(attempts) is int and attempts >= 0 else 0,
        "retry_waited_s": float(waited) if _finite_number(waited) else 0.0,
        "retry_failure_id": failure_id if isinstance(failure_id, str) else None,
        "retry_fallback_used": payload.get("retry_fallback_used") is True,
        "retry_history": [
            item
            for item in cast("list[Any]", history if isinstance(history, list) else [])
            if isinstance(item, str)
        ][-_MAX_RETRY_HISTORY:],
    }


# A completion fence saved before a dispatch that resumes the admitted turn:
# awaiting_fresh_idle, fresh_post_user_seen, fresh_idle_seen,
# completion_admission_confirmed, latest_admission_time,
# admitted_user_message_id, admitted_user_message_time.
type _ResumeFence = tuple[
    bool, bool, bool, bool, float | None, str | None, float | None
]


@dataclass(frozen=True, slots=True)
class _BackgroundJob:
    id: str
    session_id: str
    status: str
    shell_id: str | None
    kind: str = "shell"

    @property
    def works_alone(self) -> bool:
        """Whether it is running, and needs no active session to do so."""
        return self.status == "running" and self.kind != "subagent"


@dataclass(slots=True)
class RunState:
    """MCP-visible state for one root OpenCode session."""

    run_id: str
    session_id: str
    directory: Path
    agent: str
    created_at: float = field(default_factory=time.time)
    # What the run is about, for lists; runs saved before titles have none.
    title: str = ""
    task: str = ""
    phase: RunPhase = "running"
    result: str = ""
    output_base: int = 0
    error: str | None = None
    warning: str | None = None
    background_jobs_pending: int | None = None
    child_sessions: set[str] = field(default_factory=set)
    # What the last discovery pass saw of each child session (see child_agents).
    child_info: dict[str, ChildInfo] = field(default_factory=dict)
    # Children OpenCode was running at the last poll; not saved.
    active_children: set[str] = field(default_factory=set)
    # Why the run may be stuck, and since when (monotonic) that has held.
    quiet_cause: tuple[_QuietCause, float] | None = None
    # Whether the root session may start subagents; sent as session rules.
    subagents: SubagentSetting = "inherit"
    subagent_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Set once deletion or pruning has dropped the run; it is then never saved.
    removed: bool = False
    pending_permissions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Pending OpenCode forms by ID, as ``_pending_input`` describes them.
    pending_inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    activity: list[dict[str, Any]] = field(default_factory=list)
    activity_base: int = 0
    seen_message_ids: set[str] = field(default_factory=set)
    assistant_texts: dict[str, str] = field(default_factory=dict)
    tool_states: dict[str, str] = field(default_factory=dict)
    # The last assistant message at the previous poll; not saved.
    newest_assistant: str = ""
    last_output_message_id: str | None = None
    # Where the newest message's text starts in all output ever produced. Once
    # the run has finished, that is its final reply.
    reply_offset: int | None = None
    model: str | None = None
    profile_use: ProfileUse | None = field(default=None, repr=False)
    managed_profile: bool = False
    awaiting_fresh_idle: bool = False
    fresh_post_user_seen: bool = False
    fresh_idle_seen: bool = False
    completion_dispatch_generation: int = 0
    completion_admission_confirmed: bool = False
    latest_admission_time: float | None = None
    admitted_user_message_id: str | None = None
    admitted_user_message_time: float | None = None
    # Why the first prompt's admission is unknown, until the session shows it.
    initial_prompt_unconfirmed: str | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    change_generation: int = 0
    control_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    poll_task: asyncio.Task[None] | None = field(default=None, repr=False)
    child_scan_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    child_refresh_at: float = 0.0
    child_refresh_complete: bool = False
    child_permission_refresh_at: float = 0.0
    reconcile_task: asyncio.Task[dict[str, Any]] | None = field(
        default=None, repr=False
    )
    cancel_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cancel_requested: bool = False
    controls_drained: asyncio.Event = field(default_factory=asyncio.Event)
    inflight_controls: int = 0
    model_switching: bool = False
    last_capacity_reconcile_at: float = 0.0
    next_attention_poll_at: float = 0.0
    pruning: bool = False
    # Permission IDs whose reply is in flight; a second answer is refused.
    replying: set[str] = field(default_factory=set)
    # Input IDs whose answer or dismissal is in flight, likewise.
    answering: set[str] = field(default_factory=set)
    # Serialises permission replies and form answers, which share one fence.
    reply_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Inputs this service settled, by monotonic settle time.
    settled_inputs: dict[str, float] = field(default_factory=dict)
    # Automatic recovery from a transient provider error. ``retry_due_at`` is
    # set from the moment a retry is scheduled until its continuation prompt
    # is dispatched; the run stays ``running`` throughout.
    retry_due_at: float | None = None
    retry_kind: str | None = None  # "retry" or "fallback"
    retry_reason: str | None = None
    retry_attempts: int = 0
    retry_waited_s: float = 0.0
    # The failed turn (its idle message) the series of retries answers.
    retry_failure_id: str | None = None
    retry_fallback_used: bool = False
    # The run's own fallback chain; None follows the service's.
    fallback_models: tuple[str, ...] | None = None
    # Fallback switches made so far, never reset (MAX_FALLBACKS_PER_RUN).
    fallbacks_used: int = 0
    # Models that failed in this run (without variant), providers whose route
    # failed ("provider/") and those whose quota did ("provider/#paid", their
    # paid models). Fallbacks never return to them.
    fallback_ruled_out: set[str] = field(default_factory=set[str])
    # The OpenCode database file that holds this run's sessions; None, as in
    # records older than the setting, is the usual one.
    database: str | None = None
    retry_history: list[str] = field(default_factory=list)
    retry_sending: bool = False
    # Completed compactions of the root session seen so far.
    compactions: int = 0
    # Compaction messages already counted: one is seen while it runs and
    # again once finished, and after a restart.
    compaction_ids: set[str] = field(default_factory=set[str], repr=False)
    # Creation time (ms) of the newest compaction counted: older ones whose ID
    # has dropped out of compaction_ids are not counted again after a restart.
    compaction_counted_until: float = 0.0
    # Assistant messages seen, and the step count at recent compactions.
    assistant_steps: int = 0
    compaction_steps: list[int] = field(default_factory=list[int])
    compaction_loop: bool = False
    # A problem with the latest finished reply: see REPLY_FLAGS.
    reply_flag: str | None = None
    # Automatic interrupt-and-resend recoveries of a frozen stream.
    stall_recoveries: int = 0
    stall_task: asyncio.Task[None] | None = field(default=None, repr=False)
    # Not persisted: quiet past the threshold with recoveries used up.
    stalled: bool = field(default=False, repr=False)
    # Not persisted: the newest message's shape at the last poll, and when it
    # last changed. Reasoning counts as progress, though it is not output.
    progress_signature: tuple[object, ...] = field(default=(), repr=False)
    last_progress_at: float = field(default_factory=time.time, repr=False)
    # Not persisted: a run saved before compactions were tracked. Its next
    # read only records the compactions it already had, without judging them.
    compaction_baseline: bool = field(default=False, repr=False)
    retry_task: asyncio.Task[None] | None = field(default=None, repr=False)
    # Not persisted: monitor polls a newly completed run still owes, and
    # finished-turn polls that could not read the messages.
    settle_polls: int = field(default=0, repr=False)
    unread_completions: int = field(default=0, repr=False)
    # Event-loop time the latest refresh started, whoever asked for it.
    last_poll_at: float = field(default=-math.inf, repr=False)
    # Latest reading per session of the run's tree: [model, input, output,
    # reasoning, cache read, cache write, cost]. See ``usage``.
    usage_sessions: dict[str, list[Any]] = field(default_factory=dict)

    @property
    def busy(self) -> bool:
        """Whether any control operation is still awaiting a response."""
        return self.inflight_controls > 0

    @property
    def all_sessions(self) -> set[str]:
        return {self.session_id, *self.child_sessions}


def _model_records(
    listed: Iterable[object],
) -> tuple[list[dict[str, Any]], dict[str, frozenset[str]]]:
    """Read a model list into records and a catalogue of the enabled ones."""
    records: list[dict[str, Any]] = []
    catalogue: dict[str, frozenset[str]] = {}
    for item in listed:
        info = _as_dict(item)
        provider = info.get("providerID")
        identifier = info.get("id")
        if not isinstance(provider, str) or not isinstance(identifier, str):
            continue
        candidate = f"{provider}/{identifier}"
        try:
            validate_model(candidate)
        except ValueError:
            continue
        variants = frozenset(
            variant_id
            for variant in _as_list(info.get("variants"))
            if isinstance(variant_id := _as_dict(variant).get("id"), str)
        )
        if info.get("enabled") is not False:
            catalogue[candidate] = variants
        records.append({**info, "_model": candidate, "_variants": variants})
    return records, catalogue


class OpenCodeController:
    """Own a shared ``opencode serve`` process and durable v2 session runs."""

    def __init__(  # noqa: PLR0913
        self,
        binary: str,
        model: str,
        *,
        max_output_chars: int = 60_000,
        startup_timeout_s: float = 20.0,
        state_path: Path | None = None,
        max_concurrent_runs: int = 8,
        monitor_interval_s: float = 10.0,
        retention_days: float = 7.0,
        prune_opencode: bool = True,
        prune_dry_run: bool = False,
        allowed_models: list[str] | None = None,
        model_ceiling: list[str] | None = None,
        model_access: str = "allowlist",
        catalogue_ttl_s: float = 60.0,
        catalogue_settle_s: float = 3.0,
        codex_binary: str = "codex",
    ) -> None:
        if not math.isfinite(monitor_interval_s) or monitor_interval_s <= 0:
            message = "monitor_interval_s must be a positive finite number"
            raise ValueError(message)
        if not math.isfinite(catalogue_settle_s) or catalogue_settle_s < 0:
            message = "catalogue_settle_s must be finite and nonnegative"
            raise ValueError(message)
        if not math.isfinite(retention_days) or retention_days < 0:
            message = "retention_days must be finite and nonnegative"
            raise ValueError(message)
        self.monitor_interval_s = monitor_interval_s
        self.retention_days = retention_days
        self.prune_opencode = prune_opencode
        self.prune_dry_run = prune_dry_run
        self._prune_lock = asyncio.Lock()
        self._prune_scan_offset = 0
        self._prune_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._profile_release_tasks: set[asyncio.Task[None]] = set()
        self.binary = binary
        self.provider_id, self.model_id, self.model_variant = self._split_model(model)
        self.max_output_chars = max(1, max_output_chars)
        self.startup_timeout_s = startup_timeout_s
        # The configured limit is the starting value; one saved by an
        # operator (set_run_limit) replaces it until changed again.
        self.default_run_limit = max_concurrent_runs
        self.max_concurrent_runs = max_concurrent_runs
        self.compaction_model = COMPACTION_SESSION
        self.opencode_database = DATABASE_SHARED
        self.codex_enabled = False
        self.stall_minutes = DEFAULT_STALL_MINUTES
        # The setting the running OpenCode server was started with.
        self._backend_compaction_model: str | None = None
        # Set when a compaction was written by another model than expected.
        self.compaction_mismatch: str | None = None
        # When the running backend started; earlier compactions predate it.
        self._backend_started_at = 0.0
        # Until when each list may be incomplete; infinite before an answer.
        self._loading_until: dict[str, float] = {}
        self._backend_config_note: str | None = None
        self._settings_lock = asyncio.Lock()
        self._store = RunStore(state_path) if state_path else None
        self._load_service_settings()
        # Fixed for the life of the service: a backend restarted after a crash
        # must find the sessions of the runs in progress.
        self._database_setting_in_use = self.opencode_database
        self._database_in_use = _opencode_database(self.opencode_database)
        # Where records that name no file are taken to be. OPENCODE_DB has no
        # say: it may be newer than they are, and a run looked for in the wrong
        # file seems to have lost its session, so retention would delete it.
        self._usual_database = _database_file(_SHARED_DATABASE)
        self._go_quota: tuple[tuple[QuotaWindow, ...], float] | None = None
        self._go_quota_lock = asyncio.Lock()
        self._codex = CodexBackend(codex_binary)
        self._usage = UsageLedger(self._store)
        self.model_policy = ModelPolicy(
            self._store,
            model,
            allowed_models,
            model_ceiling,
            model_access=model_access,
        )
        self.catalogue_ttl_s = catalogue_ttl_s
        self.catalogue_settle_s = catalogue_settle_s
        self._catalogue_lock = asyncio.Lock()
        self._catalogue: dict[str, frozenset[str]] | None = None
        # Models known to cost nothing at a provider that charges for others.
        self._free_models: frozenset[str] = frozenset()
        self._catalogue_expires_at = 0.0
        # Curated-list providers absent from the last catalogue read.
        self.catalogue_missing_providers: tuple[str, ...] = ()
        self._process: asyncio.subprocess.Process | None = None
        self._client: httpx.AsyncClient | None = None
        self._base_url: str | None = None
        self._password: str | None = None
        self._start_lock = asyncio.Lock()
        self._admission_lock = asyncio.Lock()
        self._launching = 0
        self._runs: dict[str, RunState] = {}
        # Epoch second until which a model's provider asked for quiet, from
        # the latest rate limit any run saw; retries on it wait this out.
        self._model_cooldowns: dict[str, float] = {}
        self._session_to_run: dict[str, str] = {}
        self._state_generation = 0
        self._state_changed = asyncio.Event()
        if self._store:
            self._restore_runs()
        self._drain_task: asyncio.Task[None] | None = None
        self._closing = False
        atexit.register(self._terminate_process_sync)

    def _persist(self, run: RunState, *, preserve_updated_at: bool = False) -> None:
        """Record durable state, optionally preserving retention age.

        A run removed by deletion or pruning is never written back, even by a
        control still in flight, so it cannot reappear after a restart.
        """
        self._publish_state_change()
        if self._store is None or run.removed:
            return
        self._store.save(
            {
                "schema_version": (
                    1 if self._database_of(run) == self._usual_database else 2
                ),
                "run_id": run.run_id,
                "session_id": run.session_id,
                "directory": str(run.directory),
                "agent": run.agent,
                "title": run.title,
                "task": run.task,
                "model": run.model,
                "managed_profile": run.managed_profile,
                "awaiting_fresh_idle": run.awaiting_fresh_idle,
                "fresh_post_user_seen": run.fresh_post_user_seen,
                "fresh_idle_seen": run.fresh_idle_seen,
                "completion_dispatch_generation": run.completion_dispatch_generation,
                "completion_admission_confirmed": run.completion_admission_confirmed,
                "latest_admission_time": run.latest_admission_time,
                "admitted_user_message_id": run.admitted_user_message_id,
                "admitted_user_message_time": run.admitted_user_message_time,
                "initial_prompt_unconfirmed": run.initial_prompt_unconfirmed,
                "created_at": run.created_at,
                "phase": run.phase,
                "cancel_requested": run.cancel_requested,
                "error": run.error,
                "warning": run.warning,
                "result": run.result,
                "output_base": run.output_base,
                "children": sorted(run.child_sessions),
                "child_info": run.child_info,
                "subagents": subagents_payload(run.subagents),
                "activity": run.activity,
                "activity_base": run.activity_base,
                "seen_message_ids": sorted(run.seen_message_ids),
                "assistant_texts": run.assistant_texts,
                "tool_states": run.tool_states,
                "last_output_message_id": run.last_output_message_id,
                "reply_offset": run.reply_offset,
                "retry_due_at": run.retry_due_at,
                "retry_kind": run.retry_kind,
                "retry_reason": run.retry_reason,
                "retry_attempts": run.retry_attempts,
                "retry_waited_s": run.retry_waited_s,
                "retry_failure_id": run.retry_failure_id,
                "retry_fallback_used": run.retry_fallback_used,
                "fallback_models": (
                    list(run.fallback_models)
                    if run.fallback_models is not None
                    else None
                ),
                "fallbacks_used": run.fallbacks_used,
                "fallback_ruled_out": sorted(run.fallback_ruled_out),
                "database": run.database,
                "retry_history": run.retry_history,
                "compactions": run.compactions,
                "compaction_ids": sorted(run.compaction_ids)[-_MAX_COMPACTION_IDS:],
                "compaction_counted_until": run.compaction_counted_until,
                "assistant_steps": run.assistant_steps,
                "compaction_steps": run.compaction_steps,
                "compaction_loop": run.compaction_loop,
                "reply_flag": run.reply_flag,
                "stall_recoveries": run.stall_recoveries,
                "usage_sessions": run.usage_sessions,
                "pending_permissions": {
                    pid: {
                        "id": pid,
                        "sessionID": item.get("sessionID"),
                        "action": item.get("action"),
                    }
                    for pid, item in run.pending_permissions.items()
                },
                # Like permissions, only enough to recognise an input after a
                # restart; its fields return with the next poll.
                "pending_inputs": {
                    input_id: {
                        "id": input_id,
                        "session_id": item.get("session_id"),
                        "kind": item.get("kind"),
                        "title": item.get("title"),
                    }
                    for input_id, item in run.pending_inputs.items()
                },
            },
            preserve_updated_at=preserve_updated_at,
        )

    def _restore_runs(self) -> None:
        """Recover valid run records while isolating corrupt or older-schema rows."""
        assert self._store is not None
        saved = self._store.load_all()
        # Detect root collisions before adopting descendants. A newer parent
        # record must not be able to claim another root that loads later.
        root_owners: dict[str, str] = {}
        for payload in saved:
            try:
                _validate_saved_run(payload)
            except (KeyError, TypeError, ValueError):
                # Only a structurally valid record may own a root session.
                # Otherwise a malformed newer row could hide good saved work.
                continue
            root_id = payload["session_id"]
            run_id = payload["run_id"]
            root_owners.setdefault(root_id, run_id)
        corrected_runs: list[RunState] = []
        for payload in saved:
            try:
                _validate_saved_run(payload)
                children = payload.get("children", [])
                seen = payload.get("seen_message_ids", [])
                saved_pending: object = payload.get("pending_permissions")
                if saved_pending is None:
                    saved_pending = {}
                if not isinstance(saved_pending, dict):
                    message = "stored run has invalid pending permission IDs"
                    raise ValueError(message)  # noqa: TRY301
                saved_inputs = cast(
                    "dict[str, Any]", payload.get("pending_inputs") or {}
                )
                saved_phase = payload.get("phase", "interrupted")
                if not isinstance(children, list) or not isinstance(seen, list):
                    message = "stored run has invalid child or message IDs"
                    raise ValueError(message)  # noqa: TRY301
                run = RunState(
                    run_id=payload["run_id"],
                    session_id=payload["session_id"],
                    directory=Path(payload["directory"]),
                    agent=payload["agent"],
                    created_at=payload.get("created_at", time.time()),
                    # A run waiting on a person stays visible as waiting
                    # until a poll shows its request gone; any other live
                    # run cannot have survived the restart.
                    phase=(
                        "needs_permission"
                        if saved_phase in {"needs_permission", "needs_input"}
                        and saved_pending
                        else "needs_input"
                        if saved_phase in {"needs_permission", "needs_input"}
                        and saved_inputs
                        else "interrupted"
                        if saved_phase in _LIVE_PHASES
                        else saved_phase
                    ),
                    error=payload.get("error"),
                    warning=payload.get("warning"),
                    result=payload.get("result", ""),
                    title=_saved_text(payload.get("title")),
                    task=_saved_text(payload.get("task")),
                    model=payload.get("model"),
                    managed_profile=payload.get("managed_profile") is True,
                    awaiting_fresh_idle=payload.get("awaiting_fresh_idle") is True,
                    fresh_post_user_seen=payload.get("fresh_post_user_seen") is True,
                    fresh_idle_seen=payload.get("fresh_idle_seen") is True,
                    completion_dispatch_generation=(
                        payload.get("completion_dispatch_generation", 0)
                        if type(payload.get("completion_dispatch_generation", 0)) is int
                        else 0
                    ),
                    completion_admission_confirmed=(
                        payload.get("completion_admission_confirmed") is True
                    ),
                    latest_admission_time=(
                        float(payload["latest_admission_time"])
                        if isinstance(
                            payload.get("latest_admission_time"), (float, int)
                        )
                        else None
                    ),
                    admitted_user_message_id=(
                        payload["admitted_user_message_id"]
                        if isinstance(payload.get("admitted_user_message_id"), str)
                        else None
                    ),
                    admitted_user_message_time=(
                        float(payload["admitted_user_message_time"])
                        if isinstance(
                            payload.get("admitted_user_message_time"), (int, float)
                        )
                        else None
                    ),
                    initial_prompt_unconfirmed=payload.get(
                        "initial_prompt_unconfirmed"
                    ),
                    cancel_requested=payload.get(
                        "cancel_requested",
                        payload.get("phase") == "cancel_unconfirmed",
                    ),
                    output_base=payload.get("output_base", 0),
                    child_sessions={
                        x for x in cast("list[Any]", children) if isinstance(x, str)
                    },
                    child_info=saved_child_info(
                        payload.get("child_info"),
                        {x for x in cast("list[Any]", children) if isinstance(x, str)},
                    ),
                    subagents=saved_subagents(payload.get("subagents")),
                    activity=payload.get("activity", []),
                    activity_base=payload.get("activity_base", 0),
                    seen_message_ids={
                        x for x in cast("list[Any]", seen) if isinstance(x, str)
                    },
                    assistant_texts=cast(
                        "dict[str, str]", payload.get("assistant_texts") or {}
                    ),
                    tool_states=cast(
                        "dict[str, str]", payload.get("tool_states") or {}
                    ),
                    last_output_message_id=payload.get("last_output_message_id"),
                    reply_offset=(
                        offset
                        if type(offset := payload.get("reply_offset")) is int
                        else None
                    ),
                    **_saved_retry_state(payload),
                    compactions=_saved_count(payload.get("compactions")),
                    compaction_ids=_saved_ids(payload.get("compaction_ids")),
                    compaction_baseline="compaction_ids" not in payload,
                    compaction_counted_until=_saved_time(
                        payload.get("compaction_counted_until")
                    ),
                    assistant_steps=_saved_count(payload.get("assistant_steps")),
                    compaction_steps=_saved_steps(payload.get("compaction_steps")),
                    compaction_loop=payload.get("compaction_loop") is True,
                    reply_flag=_saved_flag(payload.get("reply_flag")),
                    stall_recoveries=_saved_count(payload.get("stall_recoveries")),
                    fallback_models=_saved_models(payload.get("fallback_models")),
                    fallbacks_used=_saved_count(payload.get("fallbacks_used")),
                    fallback_ruled_out=_saved_ids(payload.get("fallback_ruled_out")),
                    database=(
                        payload["database"]
                        if isinstance(payload.get("database"), str)
                        else None
                    ),
                    usage_sessions=_saved_usage_sessions(payload),
                    pending_permissions={
                        key: cast("dict[str, Any]", value)
                        for key, value in cast("dict[str, Any]", saved_pending).items()
                        if isinstance(value, dict)
                    },
                    pending_inputs={
                        key: {
                            "id": key,
                            "session_id": (
                                value.get("session_id")
                                if isinstance(value.get("session_id"), str)
                                else payload["session_id"]
                            ),
                            "kind": (
                                value["kind"]
                                if isinstance(value.get("kind"), str)
                                else "form"
                            ),
                            "title": (
                                value["title"]
                                if isinstance(value.get("title"), str)
                                else ""
                            ),
                        }
                        for key, value in (
                            (k, cast("dict[str, Any]", v))
                            for k, v in saved_inputs.items()
                        )
                    },
                )
            except (KeyError, TypeError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "Skipping invalid stored run %s: %s",
                    str(payload.get("run_id", "<unknown>"))[:50],
                    type(exc).__name__,
                )
                continue
            if root_owners.get(run.session_id) != run.run_id:
                logging.getLogger(__name__).warning(
                    "Skipping saved run with conflicting root session %s",
                    run.run_id,
                )
                continue
            restored_phase = payload.get("phase", "interrupted")
            needs_persistence = run.phase != restored_phase
            out_of_reach = (
                run.phase in _OCCUPYING_PHASES and self._elsewhere(run) is not None
            )
            if out_of_reach:
                # Its request cannot be answered, nor its cancellation
                # confirmed, while its database is closed. Only shown as
                # interrupted: the saved record keeps both for its return.
                run.phase = "interrupted"
                run.pending_permissions = {}
                run.pending_inputs = {}
            if needs_persistence:
                self._record(
                    run,
                    "run.recovered",
                    {"previous_phase": restored_phase, "phase": run.phase},
                )
            conflicts = {
                child
                for child in run.child_sessions
                if (
                    root_owners.get(child) not in {None, run.run_id}
                    or self._session_to_run.get(child) not in {None, run.run_id}
                )
            }
            if conflicts:
                needs_persistence = True
                run.child_sessions.difference_update(conflicts)
                run.pending_permissions = {
                    pid: item
                    for pid, item in run.pending_permissions.items()
                    if item.get("sessionID") not in conflicts
                }
                run.pending_inputs = {
                    input_id: item
                    for input_id, item in run.pending_inputs.items()
                    if item.get("session_id") not in conflicts
                }
                run.warning = (
                    f"{run.warning}; " if run.warning else ""
                ) + "child-session ownership conflict on restore"
            if len(run.child_sessions) >= _MAX_CHILDREN:
                needs_persistence = True
                run.child_sessions = set(
                    sorted(run.child_sessions)[: _MAX_CHILDREN - 1]
                )
                run.warning = (
                    f"{run.warning}; " if run.warning else ""
                ) + "saved child-session list truncated"
            if len(run.activity) > _MAX_ACTIVITY:
                dropped = len(run.activity) - _MAX_ACTIVITY
                run.activity = run.activity[dropped:]
                run.activity_base += dropped
            if len(run.seen_message_ids) > _MAX_SEEN_MESSAGES:
                run.seen_message_ids = set(
                    sorted(run.seen_message_ids)[-_MAX_SEEN_MESSAGES:]
                )
            if len(run.assistant_texts) > _MAX_TRACKED_MESSAGE_PARTS:
                run.assistant_texts = dict(
                    list(run.assistant_texts.items())[-_MAX_TRACKED_MESSAGE_PARTS:]
                )
            if len(run.tool_states) > _MAX_TOOL_STATES:
                run.tool_states = dict(
                    list(run.tool_states.items())[-_MAX_TOOL_STATES:]
                )
            if len(run.result) > _MAX_RETAINED_OUTPUT_CHARS:
                dropped = len(run.result) - _MAX_RETAINED_OUTPUT_CHARS
                run.result = run.result[dropped:]
                run.output_base += dropped
            self._runs[run.run_id] = run
            if is_codex_session(run.session_id):
                # Nothing that was still to come has outlived the old process.
                run.awaiting_fresh_idle = False
                self._codex.adopt(
                    run.session_id,
                    directory=str(run.directory),
                    agent=run.agent,
                    model=run.model or "",
                    subagents="none" if run.subagents == "none" else "inherit",
                )
            for session_id in run.all_sessions:
                self._session_to_run[session_id] = run.run_id
            if needs_persistence and not out_of_reach:
                corrected_runs.append(run)
        # Persist only after every saved row has been inspected. This does not
        # alter the input order used for root-session ownership selection.
        # Without this write, raw SQLite permanently reports stale `running`
        # rows even though the restored controller reports `interrupted`.
        for run in corrected_runs:
            self._persist(run)

    @property
    def monitoring(self) -> bool:
        """Whether an autonomous watcher is running independently of MCP calls."""
        task = self._monitor_task
        return task is not None and not task.done()

    @property
    def state_generation(self) -> int:
        """Monotonic counter bumped whenever observable run state may have changed."""
        return self._state_generation

    def _publish_state_change(self) -> None:
        """Advance the generation and wake every current waiter exactly once."""
        self._state_generation += 1
        changed, self._state_changed = self._state_changed, asyncio.Event()
        changed.set()

    async def wait_for_state_change(self, after: int, timeout_s: float) -> int:
        """Wait until the generation differs from ``after`` or ``timeout_s`` passes.

        Returns the current generation (unchanged on timeout). This is a hint for
        observers, not a complete event log: observers must still refresh
        periodically because some transient fields change without a publication.
        """
        if not math.isfinite(timeout_s) or timeout_s < 0:
            message = "timeout_s must be a finite nonnegative number"
            raise ValueError(message)
        if self._state_generation != after or timeout_s == 0:
            return self._state_generation
        # No await between the generation check and this capture, so a
        # publication cannot slip in unseen.
        changed = self._state_changed
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), timeout=timeout_s)
        return self._state_generation

    def start_monitoring(self) -> None:
        """Begin the service-owned periodic liveness monitor exactly once."""
        if self._closing:
            message = "controller is closed"
            raise RuntimeError(message)
        if self.monitoring:
            return
        task = asyncio.create_task(
            self._monitor_active_runs(),
            name="subagents-liveness-monitor",
        )
        self._monitor_task = task
        task.add_done_callback(self._monitor_finished)
        if self.retention_days > 0 and (
            self._prune_task is None or self._prune_task.done()
        ):
            self._prune_task = asyncio.create_task(
                self._prune_periodically(),
                name="subagents-retention-cleanup",
            )
            self._prune_task.add_done_callback(self._prune_task_finished)

    def _monitor_finished(self, task: asyncio.Task[None]) -> None:
        """Consume monitor failures so they are not hidden from operations."""
        if self._monitor_task is task:
            self._monitor_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logging.getLogger(__name__).error(
                "Subagents liveness monitor exited: %s: %s",
                type(error).__name__,
                error,
            )

    def _safe_to_prune(self, run: RunState) -> bool:
        """Only delete old terminal records with no unresolved live work.

        A run in the other database is kept: its record is all that still
        names its sessions there.
        """
        return (
            run.phase in _PRUNABLE_PHASES
            and self._elsewhere(run) is None
            and not run.pruning
            and not run.pending_permissions
            and not run.pending_inputs
            and (not run.cancel_requested or run.phase == "cancelled")
            and not run.busy
            and not run.cancel_lock.locked()
            and not run.child_scan_lock.locked()
            and (run.poll_task is None or run.poll_task.done())
            and (run.reconcile_task is None or run.reconcile_task.done())
        )

    async def prune_expired_runs(self) -> int:
        """Prune expired MCP records after safely deleting owned OpenCode data."""
        store = self._store
        if store is None or self.retention_days <= 0 or self._closing:
            return 0
        cutoff = time.time() - self.retention_days * 86_400
        deleted = 0
        async with self._prune_lock:
            # Runs in another database stay, so they must not fill the batches.
            reachable = {self._database_in_use}
            if self.codex_enabled:
                reachable.add(_CODEX_DATABASE)
            in_reach = (self._usual_database, reachable)
            candidates = await asyncio.to_thread(
                store.expired_run_ids,
                cutoff,
                limit=_PRUNE_BATCH_LIMIT,
                offset=self._prune_scan_offset,
                database=in_reach,
            )
            if not candidates and self._prune_scan_offset:
                self._prune_scan_offset = 0
                candidates = await asyncio.to_thread(
                    store.expired_run_ids,
                    cutoff,
                    limit=_PRUNE_BATCH_LIMIT,
                    database=in_reach,
                )
            # Advance past skipped candidates too: a handful of permanently
            # blocked sessions must not starve later eligible records.
            self._prune_scan_offset += len(candidates)
            for run_id in candidates:
                if self._closing:
                    break
                run = self._runs.get(run_id)
                if run is None:
                    # A corrupt or unknown row is not enough ownership evidence.
                    continue
                async with run.control_lock:
                    if self._runs.get(run_id) is not run or not self._safe_to_prune(
                        run
                    ):
                        continue
                    if self.prune_dry_run:
                        logging.getLogger(__name__).info(
                            "Retention dry-run candidate: %s (%s)",
                            run_id,
                            run.phase,
                        )
                        continue
                    run.pruning = True
                try:
                    if self.prune_opencode and not await self._prune_opencode_run(run):
                        continue
                    if not self.prune_opencode:
                        async with asyncio.timeout(_PRUNE_OPENCODE_TIMEOUT_S):
                            session_ids = await self._prune_owned_tree(run)
                            if (
                                session_ids is None
                                or await self._background_jobs(session_ids) != ()
                            ):
                                continue
                    async with run.control_lock:
                        # Keep the OpenCode deletion before removal of the only
                        # durable run -> session ownership record.
                        if not await asyncio.to_thread(
                            store.delete_expired_run, run_id, cutoff
                        ):
                            continue
                        self._runs.pop(run_id, None)
                        run.removed = True
                        self._publish_state_change()
                        for session_id in run.all_sessions:
                            if self._session_to_run.get(session_id) == run_id:
                                self._session_to_run.pop(session_id, None)
                        deleted += 1
                except Exception:  # Retain for a later attempt
                    logging.getLogger(__name__).exception(
                        "Pruning failed for %s; retaining MCP ownership", run_id
                    )
                finally:
                    async with run.control_lock:
                        run.pruning = False
        if deleted:
            logging.getLogger(__name__).info(
                "Pruned %d inactive run(s) older than %.2f days",
                deleted,
                self.retention_days,
            )
        return deleted

    async def _prune_owned_tree(self, run: RunState) -> set[str] | None:
        """Resolve the entire MCP-owned descendant graph before deletion."""
        session_ids = run.all_sessions
        if len(session_ids) > _MAX_CHILDREN:
            return None
        foreign_roots = {
            other.session_id
            for other in self._runs.values()
            if other.run_id != run.run_id
        }
        seen: set[str] = set()
        queue = sorted(session_ids)
        while queue:
            if len(session_ids) > _MAX_CHILDREN:
                return None
            parent_id = queue.pop(0)
            if parent_id in seen:
                continue
            seen.add(parent_id)
            claimed = self._session_to_run.get(parent_id)
            if parent_id in foreign_roots or claimed not in {None, run.run_id}:
                return None
            try:
                children, complete = await self._list_direct_children(parent_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == _HTTP_NOT_FOUND:
                    continue
                raise
            if not complete:
                return None
            for child in children:
                child_id = child.get("id")
                if not isinstance(child_id, str) or not child_id:
                    return None
                advertised_parent = child.get("parentID")
                if advertised_parent not in (None, parent_id):
                    return None
                claimed = self._session_to_run.get(child_id)
                if child_id in foreign_roots or claimed not in {None, run.run_id}:
                    return None
                if child_id not in session_ids:
                    session_ids.add(child_id)
                    queue.append(child_id)
        return session_ids

    async def _prune_opencode_run(self, run: RunState) -> bool:
        """Delete only a verified idle MCP-owned OpenCode session tree."""
        try:
            async with asyncio.timeout(_prune_limit_s(run)):
                return await self._prune_opencode_verified(run)
        except TimeoutError:
            logging.getLogger(__name__).warning(
                "OpenCode cleanup deadline reached for %s; retaining MCP record",
                run.run_id,
            )
            return False

    async def _prune_opencode_verified(self, run: RunState) -> bool:
        """Fail closed on active work, ambiguous ownership or incomplete APIs."""
        if not is_codex_session(run.session_id):
            await self._ensure_server()
        session_ids = await self._prune_owned_tree(run)
        if session_ids is None:
            return False
        other_roots = {
            other.session_id
            for other in self._runs.values()
            if other.run_id != run.run_id
        }
        if session_ids & other_roots:
            return False

        async def active_sessions() -> set[str] | None:
            response = await self._read_active(run.session_id)
            active_data = _as_dict(response.json()).get("data")
            if not isinstance(active_data, dict):
                return None
            return set(cast("dict[str, Any]", active_data))

        active = await active_sessions()
        if active is None or active & session_ids:
            return False

        inspect_limit = asyncio.Semaphore(_PRUNE_INSPECT_CONCURRENCY)

        async def inspect(session_id: str) -> tuple[str, bool] | None:
            async with inspect_limit:
                try:
                    reply = await self._request("GET", f"/api/session/{session_id}")
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == _HTTP_NOT_FOUND:
                        return session_id, False
                    raise
                raw_data = _as_dict(reply.json()).get("data")
                if not isinstance(raw_data, dict):
                    return None
                data = cast("dict[str, Any]", raw_data)
                actual_id = data.get("id")
                if actual_id is not None and actual_id != session_id:
                    return None
                if session_id == run.session_id:
                    if data.get("parentID"):
                        # MCP root sessions cannot be another run's children.
                        return None
                elif data.get("parentID") not in session_ids:
                    # A corrupted stored child ID must not become a licence
                    # to delete an unrelated native OpenCode session.
                    return None
                native_directory = _session_directory(data)
                if native_directory not in {None, str(run.directory)}:
                    # A session moved to a different project/workspace should
                    # not be silently deleted by this original MCP owner.
                    return None
                time_data = data.get("time")
                if time_data is not None:
                    if not isinstance(time_data, dict):
                        return None
                    time_fields = cast("dict[str, Any]", time_data)
                    busy_at = time_fields.get("busy")
                    idle_at = time_fields.get("idle")
                    if busy_at is not None and (
                        not isinstance(busy_at, (int, float))
                        or not isinstance(idle_at, (int, float))
                        or idle_at < busy_at
                    ):
                        # The active map is scoped to this daemon, while
                        # persisted busy/idle timestamps survive it.
                        return None
                for suffix in ("permission", "inbox"):
                    response = await self._request(
                        "GET", f"/api/session/{session_id}/{suffix}"
                    )
                    pending = _as_dict(response.json()).get("data")
                    if not isinstance(pending, list) or pending:
                        return None
                return session_id, True

        states = await asyncio.gather(*(inspect(sid) for sid in sorted(session_ids)))
        if any(state is None for state in states):
            return False
        existing = {
            session_id
            for item in states
            if item is not None
            for session_id, exists in (item,)
            if exists
        }
        # Persist newly discovered descendants *before* issuing an irreversible
        # backend DELETE. On a partial failure, a missing root could no longer
        # lead us back to these children on a subsequent cleanup attempt.
        newly_discovered = session_ids - run.all_sessions
        if newly_discovered:
            async with run.control_lock:
                run.child_sessions.update(newly_discovered)
                for session_id in newly_discovered:
                    self._session_to_run[session_id] = run.run_id
                self._record(
                    run,
                    "retention.discovered_descendants",
                    {"count": len(newly_discovered)},
                )
                self._notify(run, preserve_updated_at=True)

        if await self._background_jobs(session_ids) != ():
            return False
        if (active := await active_sessions()) is None or active & session_ids:
            # Check foreground after the job outbox: a job can wake a session
            # as its notice is delivered and it disappears from the outbox.
            return False

        # The public deletion API cascades from the root to its messages,
        # history and children. Work through surviving orphans separately when
        # an older OpenCode generation has already lost its parent record.
        async def delete_session(session_id: str) -> None:
            try:
                await self._request(
                    "DELETE",
                    f"/api/session/{session_id}",
                    params={"directory": str(run.directory)},
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != _HTTP_NOT_FOUND:
                    raise

        if run.session_id in existing:
            await delete_session(run.session_id)

        # Verify cascade and remove any session left behind by an old backend.
        remaining: set[str] = set()
        for session_id in sorted(existing):
            try:
                await self._request("GET", f"/api/session/{session_id}")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != _HTTP_NOT_FOUND:
                    raise
            else:
                remaining.add(session_id)
        for session_id in sorted(remaining):
            await delete_session(session_id)
        for session_id in sorted(remaining):
            try:
                await self._request("GET", f"/api/session/{session_id}")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != _HTTP_NOT_FOUND:
                    raise
            else:
                return False
        return True

    def _prune_task_finished(self, task: asyncio.Task[None]) -> None:
        """Consume retention cleanup errors without ending liveness monitoring."""
        if self._prune_task is task:
            self._prune_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logging.getLogger(__name__).error(
                "Retention cleanup exited unexpectedly: %s", error
            )

    async def _prune_periodically(self) -> None:
        """Run retention independently of polling, including at startup."""
        while not self._closing:
            try:
                await self.prune_expired_runs()
            except Exception:  # One cleanup failure cannot kill future sweeps.
                logging.getLogger(__name__).exception("Retention cleanup failed")
            await asyncio.sleep(_PRUNE_INTERVAL_S)

    @staticmethod
    def _monitored(run: RunState) -> bool:
        """Whether the periodic monitor refreshes this run.

        A run restored mid-retry is ``interrupted`` but still owes its
        continuation prompt; one poll re-arms the retry.
        """
        return (
            run.phase in _LIVE_PHASES
            or (run.phase == "interrupted" and run.retry_due_at is not None)
            or (run.phase == "completed" and run.settle_polls > 0)
        )

    async def _monitor_active_runs(self) -> None:
        """Periodically refresh active runs without depending on client polling."""
        parallel = asyncio.Semaphore(_MONITOR_CONCURRENT_POLLS)

        async def inspect(run: RunState) -> None:
            async with parallel:
                if not self._monitored(run) or self._closing:
                    return
                try:
                    async with asyncio.timeout(_MONITOR_REFRESH_TIMEOUT_S):
                        await self._poll(run)
                except TimeoutError:
                    logging.getLogger(__name__).debug(
                        "Background poll still pending for run %s", run.run_id
                    )
                except Exception:  # One failed run must not kill the monitor.
                    logging.getLogger(__name__).exception(
                        "Background poll failed for run %s", run.run_id
                    )

        while not self._closing:
            await asyncio.sleep(self.monitor_interval_s)
            if self._closing:
                break
            candidates = [run for run in self._runs.values() if self._monitored(run)]
            if candidates:
                await asyncio.gather(*(inspect(run) for run in candidates))

    def list_runs(
        self,
        *,
        status: RunPhase | None = None,
        before: tuple[float, str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Summarize runs in descending creation order, breaking ties by run ID."""
        runs = sorted(
            (
                run
                for run in self._runs.values()
                if (status is None or run.phase == status)
                and (before is None or (run.created_at, run.run_id) < before)
            ),
            key=lambda run: (run.created_at, run.run_id),
            reverse=True,
        )
        return [
            {
                "run_id": r.run_id,
                **({"title": r.title} if r.title else {}),
                "session_id": r.session_id,
                "path": str(r.directory),
                "agent": r.agent,
                "model": r.model,
                "status": r.phase,
                "created_at": r.created_at,
                **({"error": r.error} if status == "failed" else {}),
            }
            for r in runs[:limit]
        ]

    def observe(self) -> Observation:
        """Return a read-only operator snapshot for local observability surfaces.

        Synchronous and side-effect free: it performs no I/O and reads only
        counters and metadata already held in memory, so one snapshot is
        consistent within a single event-loop step. Run output, activity
        payloads, permission contents and credentials are never included; of
        the task only the title, which may be its first line.
        """
        process = self._process
        running = process is not None and process.returncode is None
        retention_task = self._prune_task
        runs = [
            self._observe_run(run)
            for run in sorted(
                self._runs.values(), key=lambda item: item.created_at, reverse=True
            )
        ]
        return Observation(
            service=ServiceObservation(
                observed_at=time.time(),
                state_generation=self._state_generation,
                closing=self._closing,
                monitoring=self.monitoring,
                retention_task_running=(
                    retention_task is not None and not retention_task.done()
                ),
                retention_days=self.retention_days,
                prune_opencode=self.prune_opencode,
                prune_dry_run=self.prune_dry_run,
                opencode=OpenCodeProcessObservation(
                    running=running,
                    pid=process.pid if running and process is not None else None,
                    base_url=self._base_url if running else None,
                ),
                capacity=CapacityObservation(
                    occupied=sum(
                        1
                        for item in self._runs.values()
                        if item.phase in _OCCUPYING_PHASES
                    ),
                    launching=self._launching,
                    max=self.max_concurrent_runs,
                    configured_max=self.default_run_limit,
                    limit_ceiling=MAX_RUN_LIMIT,
                ),
                model_policy=self.model_policy.as_dict(),
            ),
            runs=runs,
            usage=self._usage.summary(time.time()),
        )

    @staticmethod
    def _observe_run(run: RunState) -> RunObservation:
        """Summarise one run with counters and metadata only."""
        last_activity_type: str | None = None
        last_activity_at: float | None = None
        if run.activity:
            last = run.activity[-1]
            recorded_type = last.get("type")
            recorded_at = last.get("at")
            if isinstance(recorded_type, str):
                last_activity_type = recorded_type
            if isinstance(recorded_at, (int, float)):
                last_activity_at = float(recorded_at)
        poll_task = run.poll_task
        return RunObservation(
            run_id=run.run_id,
            session_id=run.session_id,
            title=run.title,
            agent=run.agent,
            model=run.model,
            path=str(run.directory),
            phase=run.phase,
            created_at=run.created_at,
            child_count=len(run.child_sessions),
            child_running=sum(
                1 for info in run.child_info.values() if info["status"] == "running"
            )
            if run.phase in _LIVE_PHASES
            else 0,
            subagents=subagents_payload(run.subagents),
            pending_permission_count=len(run.pending_permissions),
            pending_input_count=len(run.pending_inputs),
            busy=run.busy,
            cancel_requested=run.cancel_requested,
            model_switching=run.model_switching,
            awaiting_fresh_idle=run.awaiting_fresh_idle,
            polling=poll_task is not None and not poll_task.done(),
            pruning=run.pruning,
            managed_profile=run.managed_profile,
            profile_reserved=run.profile_use is not None,
            error=run.error,
            warning=run.warning,
            activity_cursor=run.activity_base + len(run.activity),
            last_activity_type=last_activity_type,
            last_activity_at=last_activity_at,
            output_chars=run.output_base + len(run.result),
            retry_due_at=run.retry_due_at,
            flags=_run_flags(run),
            compactions=run.compactions,
            usage=run_sums(
                [
                    (tuple(int(v) for v in reading[1:6]), float(reading[6]))
                    for reading in run.usage_sessions.values()
                ]
            )
            if run.usage_sessions
            else None,
        )

    def inspect_run(
        self,
        run_id: str,
        *,
        cursor: int | None = None,
        activity_limit: int = 200,
        output_tail_chars: int = 20_000,
    ) -> RunInspection:
        """Return one run's operator detail without contacting OpenCode.

        Read-only and synchronous like ``observe``. Unlike ``observe`` it
        includes permission requests, activity payloads and output text, so it
        belongs only behind an authenticated local operator surface. Without a
        cursor the newest ``activity_limit`` entries are returned; with one,
        entries from that absolute cursor onwards.
        """
        run = self._require_run(run_id)
        limit = max(1, activity_limit)
        end = run.activity_base + len(run.activity)
        if cursor is None:
            start = max(run.activity_base, end - limit)
        else:
            start = min(max(cursor, run.activity_base), end)
        first = start - run.activity_base
        window = [dict(entry) for entry in run.activity[first : first + limit]]
        tail = run.result[-output_tail_chars:] if output_tail_chars > 0 else ""
        total = run.output_base + len(run.result)
        return RunInspection(
            run=self._observe_run(run),
            permissions=[dict(item) for item in run.pending_permissions.values()],
            inputs=[dict(item) for item in run.pending_inputs.values()],
            child_sessions=sorted(run.child_sessions),
            children=self._observe_children(run),
            activity=window,
            activity_start=start,
            activity_cursor=start + len(window),
            activity_gap=cursor is not None and cursor < run.activity_base,
            output_tail=tail,
            output_tail_offset=total - len(tail),
            output_total=total,
            reply_offset=run.reply_offset,
            task=run.task,
        )

    @staticmethod
    def _observe_children(run: RunState) -> list[ChildObservation]:
        """The run's child sessions in tree order, oldest sibling first."""
        info = {
            session_id: run.child_info.get(session_id)
            or ChildInfo(
                parent_id=None,
                title="",
                agent=None,
                model=None,
                status="idle",
                created_at=None,
                updated_at=None,
            )
            for session_id in run.child_sessions
        }
        depths = child_depths(run.session_id, info)
        by_parent: dict[str | None, list[str]] = {}
        for session_id, item in info.items():
            parent = item["parent_id"] if depths[session_id] > 1 else None
            by_parent.setdefault(parent, []).append(session_id)
        for siblings in by_parent.values():
            siblings.sort(key=lambda sid: (info[sid]["created_at"] or 0.0, sid))
        ordered: list[str] = []
        stack = list(reversed(by_parent.get(None, [])))
        while stack:
            session_id = stack.pop()
            ordered.append(session_id)
            stack.extend(reversed(by_parent.get(session_id, [])))
        # A malformed parent chain must not hide a child.
        ordered.extend(sorted(set(info) - set(ordered)))

        def usage(session_id: str) -> Sums | None:
            reading = run.usage_sessions.get(session_id)
            if reading is None:
                return None
            return run_sums([(tuple(int(v) for v in reading[1:6]), float(reading[6]))])

        return [
            ChildObservation(
                session_id=session_id,
                parent_id=info[session_id]["parent_id"],
                depth=depths[session_id],
                title=info[session_id]["title"],
                agent=info[session_id]["agent"],
                model=info[session_id]["model"],
                status=info[session_id]["status"],
                created_at=info[session_id]["created_at"],
                updated_at=info[session_id]["updated_at"],
                usage=usage(session_id),
            )
            for session_id in ordered
        ]

    @staticmethod
    def _split_model(model: str) -> tuple[str, str, str | None]:
        provider, sep, rest = model.partition("/")
        if not sep or not provider or not rest:
            msg = f"OpenCode model must be provider/model, got {model!r}"
            raise ValueError(msg)
        model_id, hash_sep, variant = rest.partition("#")
        if not model_id:
            msg = f"OpenCode model must be provider/model, got {model!r}"
            raise ValueError(msg)
        return provider, model_id, variant if hash_sep else None

    def _model_body(self, model: str | None = None) -> dict[str, str]:
        """Resolve explicit model or the runtime's current default."""
        return model_body(model or self.model_policy.default)

    async def _ensure_server(self) -> None:
        if self._closing:
            raise RuntimeError("controller is closed")
        if (
            self._process is not None
            and self._process.returncode is None
            and self._client is not None
            and self._password is not None
        ):
            return
        async with self._start_lock:
            if self._closing:
                raise RuntimeError("controller is closed")
            if (
                self._process is not None
                and self._process.returncode is None
                and self._client is not None
                and self._password is not None
            ):
                return

            if self._process is not None or self._client is not None:
                await self._stop_server()

            port = _free_port()
            self._base_url = f"http://127.0.0.1:{port}"
            compaction, compaction_note = self._backend_compaction()
            environment, applied = _backend_environment(
                self._backend_config(compaction), self._database_setting_in_use
            )
            try:
                self._process = await asyncio.create_subprocess_exec(
                    self.binary,
                    "serve",
                    "--hostname",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=environment,
                    # Its own process group, so stopping it also stops the shells
                    # and tools its agents started.
                    start_new_session=True,
                )
            except (FileNotFoundError, PermissionError) as exc:
                message = f"OpenCode cannot be run ({self.binary}). {INSTALL_HINT}."
                raise RuntimeError(message) from exc
            process = self._process
            self._backend_started_at = time.time()
            self._loading_until = dict.fromkeys(_LIST_SETTLE_S, math.inf)
            self._backend_compaction_model = compaction
            self._backend_config_note = compaction_note
            if not applied:
                # The override could not be merged into the operator's value.
                self._backend_compaction_model = COMPACTION_OPENCODE
                self._backend_config_note = (
                    "OPENCODE_CONFIG_CONTENT in the service's environment is not a "
                    "JSON object, so the compaction setting could not be applied"
                )
            assert process.stdout is not None
            password: str | None = None
            printed: deque[str] = deque(maxlen=_STARTUP_OUTPUT_LINES)
            deadline = time.monotonic() + self.startup_timeout_s
            last_error = "server did not print its password"
            while time.monotonic() < deadline:
                if process.returncode is not None:
                    last_error = f"opencode serve exited with code {process.returncode}"
                    break
                if self._closing:
                    last_error = "the service is shutting down"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(
                        process.stdout.readline(), timeout=min(remaining, 1.0)
                    )
                except TimeoutError:
                    continue
                if not raw:
                    await asyncio.sleep(0.05)
                    continue
                line = raw.decode("utf-8", "replace")
                match = _PASSWORD_RE.search(line)
                if match:
                    password = match.group(1)
                    break
                printed.append(line)
            if password is None:
                if process.returncode is not None:
                    printed.extend(await self._remaining_output(process.stdout))
                await self._stop_server()
                reason = last_words(list(printed))
                raise RuntimeError(f"{last_error}: {reason}" if reason else last_error)
            self._password = password
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                auth=("opencode", password),
                timeout=10.0,
            )
            self._drain_task = asyncio.create_task(self._drain(process.stdout))
            client = self._client
            last_error = "server did not become healthy"
            while time.monotonic() < deadline:
                if process.returncode is not None:
                    last_error = f"opencode serve exited with code {process.returncode}"
                    break
                if self._closing:
                    last_error = "the service is shutting down"
                    break
                try:
                    response = await client.get("/api/info")
                    if response.is_success:
                        self._publish_state_change()
                        return
                    last_error = f"health returned HTTP {response.status_code}"
                except httpx.HTTPError as exc:
                    last_error = str(exc)
                await asyncio.sleep(0.1)

            await self._stop_server()
            raise RuntimeError(last_error)

    @staticmethod
    async def _remaining_output(stream: asyncio.StreamReader) -> list[str]:
        """Read what a server that has just exited still had to say."""
        try:
            async with asyncio.timeout(1):
                raw = await stream.read(65536)
        except (TimeoutError, OSError):
            return []
        text = raw.decode("utf-8", "replace")
        return [] if _PASSWORD_RE.search(text) else text.splitlines()

    @staticmethod
    async def _drain(stream: asyncio.StreamReader) -> None:
        """Discard serve log output so the captured pipe never blocks."""
        try:
            while True:
                # Fixed-size reads: readline gives up for good on a line
                # longer than the stream's limit, and the pipe then fills.
                chunk = await stream.read(65536)
                if not chunk:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - background log drain must never fail
            return

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = 10.0,
    ) -> httpx.Response:
        if handles(path, body, params or {}):
            if self._closing:
                raise RuntimeError("controller is closed")
            if not self.codex_enabled:
                raise httpx.ConnectError("Codex is off")
            return await self._codex.request(method, path, body=body, params=params)
        await self._ensure_server()
        assert self._client is not None
        response = await self._client.request(
            method,
            path,
            params=params,
            json=body,
            timeout=timeout,
        )
        response.raise_for_status()
        return response

    async def _read_active(
        self, session_id: str, timeout: float | None = 10.0
    ) -> httpx.Response:
        """Ask the backend that ``session_id`` is in for its active sessions."""
        if is_codex_session(session_id):
            return httpx.Response(200, json={"data": self._codex.active()})
        return await self._request("GET", "/api/session/active", timeout=timeout)

    async def _background_jobs(
        self, session_ids: set[str] | None, *, root: str | None = None
    ) -> tuple[_BackgroundJob, ...] | None:
        """Read the job outbox, including settled jobs whose notices are pending."""
        if is_codex_session(root) or (
            session_ids and all(map(is_codex_session, session_ids))
        ):
            # Codex has no such jobs: a command it starts belongs to its turn.
            return ()
        # For a quiescence check, filter by known owners locally so a deleted
        # intermediate session cannot hide jobs from its known descendants.
        # For a stop, require native confirmation of the current root lineage.
        params = {"sessionID": root, "descendants": "true"} if root else None
        try:
            async with asyncio.timeout(_BACKGROUND_JOB_IO_TIMEOUT_S):
                reply = await self._request("GET", _BACKGROUND_JOB_PATH, params=params)
                data = _as_dict(reply.json()).get("data")
        except (httpx.HTTPError, ValueError, TimeoutError, RuntimeError):
            return None
        if not isinstance(data, list):
            return None
        items = _as_list(data)
        if len(items) > _MAX_BACKGROUND_JOBS:
            return None
        jobs: list[_BackgroundJob] = []
        for item in items:
            entry = _as_dict(item)
            owner = entry.get("sessionID")
            if not isinstance(owner, str) or not owner:
                return None
            if session_ids is not None and owner not in session_ids:
                if root is not None:
                    return None
                continue
            match entry:
                case {"id": str(job_id), "kind": str(kind), "status": str(status)}:
                    shell_id = entry.get("shellID") if kind == "shell" else None
                    if (
                        not job_id
                        or kind not in _JOB_KINDS
                        or status not in _JOB_STATUSES
                        or (kind == "shell" and not shell_id)
                        or (shell_id is not None and not isinstance(shell_id, str))
                    ):
                        return None
                    jobs.append(_BackgroundJob(job_id, owner, status, shell_id, kind))
                case _:
                    return None
        return tuple(jobs)

    async def background_job_api_available(self) -> bool:
        """Check the experimental job-list contract without exposing job data."""
        return await self._background_jobs(None) is not None

    async def _owned_background_jobs(
        self, run: RunState
    ) -> tuple[_BackgroundJob, ...] | None:
        """Fence a new terminal phase against work in known descendant sessions."""
        return await self._background_jobs(run.all_sessions)

    async def _active_sessions(self, run: RunState) -> set[str] | None:
        try:
            reply = await self._read_active(
                run.session_id, _BACKGROUND_JOB_IO_TIMEOUT_S
            )
            data = _as_dict(reply.json()).get("data")
        except (httpx.HTTPError, ValueError):
            return None
        return set(cast("dict[str, Any]", data)) if isinstance(data, dict) else None

    def _load_service_settings(self) -> None:
        """Adopt a saved run limit; a malformed record keeps the configured one."""
        if self._store is None:
            return
        try:
            saved = self._store.get_setting(_SERVICE_SETTINGS_KEY) or {}
        except (OSError, sqlite3.Error, TypeError, ValueError):
            logging.getLogger(__name__).warning(
                "Saved service settings are unreadable; using the configured limit"
            )
            return
        limit = saved.get("max_concurrent_runs")
        if type(limit) is int and 1 <= limit <= MAX_RUN_LIMIT:
            self.max_concurrent_runs = limit
        stall = saved.get("stall_minutes")
        if type(stall) is int and 0 <= stall <= MAX_STALL_MINUTES:
            self.stall_minutes = stall
        compaction = saved.get("compaction_model")
        if isinstance(compaction, str) and self._usable_compaction_model(compaction):
            self.compaction_model = compaction
        if saved.get("opencode_database") in _DATABASES:
            self.opencode_database = saved["opencode_database"]
        self.codex_enabled = saved.get("codex") is True

    def _usable_compaction_model(self, value: str) -> bool:
        if value in {COMPACTION_SESSION, COMPACTION_OPENCODE}:
            return True
        try:
            validate_model(value)
        except ValueError:
            return False
        return True

    def _backend_compaction(self) -> tuple[str, str | None]:
        """The compaction setting a new backend gets, and why it differs.

        A saved model is checked against the model policy now, not only when
        it was saved: one the policy no longer allows is not handed history.
        The check needs no catalogue, which is not available before OpenCode
        starts; a name OpenCode does not know is never used for compaction.
        """
        setting = self.compaction_model
        if setting in {COMPACTION_SESSION, COMPACTION_OPENCODE}:
            return setting, None
        if self.model_policy.could_permit(setting):
            return setting, None
        return COMPACTION_SESSION, (
            f"the saved compaction model {setting} is not allowed by the current "
            "model policy, so runs compact with their own model"
        )

    @staticmethod
    def _backend_config(setting: str) -> dict[str, Any] | None:
        """Configuration this service layers over the user's for its server."""
        if setting == COMPACTION_OPENCODE:
            return None
        model = _SESSION_MODEL_SENTINEL if setting == COMPACTION_SESSION else setting
        return {"agents": {"compaction": {"model": model}}}

    async def _save_service_settings(self, **changes: object) -> None:
        if self._store is None:
            return
        store = self._store

        def write() -> None:
            try:
                current = store.get_setting(_SERVICE_SETTINGS_KEY) or {}
            except (TypeError, ValueError):
                # Not JSON, or not an object: as at startup, start afresh so a
                # save repairs it.
                current = {}
            store.set_setting(_SERVICE_SETTINGS_KEY, {**current, **changes})

        # Read-modify-write: two saves at once must not lose each other's key.
        async with self._settings_lock:
            await asyncio.to_thread(write)

    def service_settings(self) -> dict[str, Any]:
        """Describe the operator-adjustable service settings."""
        settings: dict[str, Any] = {
            "max_concurrent_runs": self.max_concurrent_runs,
            "configured_max_concurrent_runs": self.default_run_limit,
            "max_run_limit": MAX_RUN_LIMIT,
            "occupied": sum(r.phase in _OCCUPYING_PHASES for r in self._runs.values()),
            "compaction_model": self.compaction_model,
            "opencode_database": self.opencode_database,
            "opencode_database_file": self._database_in_use,
            "stall_minutes": self.stall_minutes,
            "codex": self.codex_enabled,
        }
        chosen = _opencode_database(self.opencode_database)
        if chosen != self._database_in_use:
            settings["opencode_database_note"] = (
                f"the service restart changes the file to {chosen}"
            )
        running = self._backend_compaction_model
        warning = self.compaction_mismatch
        if (
            running is not None
            and running not in {COMPACTION_SESSION, COMPACTION_OPENCODE}
            and not self.model_policy.could_permit(running)
        ):
            warning = (
                f"the running OpenCode compacts with {running}, which the model "
                "policy no longer allows; restart the service to stop it"
            )
        # Why the running backend differs from the setting, when it does.
        if self._backend_config_note is not None:
            warning = self._backend_config_note
        if warning is not None:
            settings["compaction_warning"] = warning
        if running is not None and running != self.compaction_model:
            settings["compaction_model_in_use"] = running
            if self._backend_config_note is None:
                settings["compaction_model_note"] = (
                    "takes effect when OpenCode next starts (service restart)"
                )
        return settings

    async def set_run_limit(self, value: object) -> dict[str, Any]:
        """Change how many runs may be active at once, and keep it across restarts.

        Lowering the limit stops no run: it only holds back new launches until
        enough runs finish.
        """
        if type(value) is not int or not 1 <= value <= MAX_RUN_LIMIT:
            return {
                "ok": False,
                "error": f"max_concurrent_runs must be a whole number from 1 to "
                f"{MAX_RUN_LIMIT}",
            }
        try:
            await self._save_service_settings(max_concurrent_runs=value)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"could not save the limit: {exc}"}
        changed = value != self.max_concurrent_runs
        self.max_concurrent_runs = value
        if changed:
            self._publish_state_change()
        return {"ok": True, "changed": changed, **self.service_settings()}

    async def set_compaction_model(self, value: object) -> dict[str, Any]:
        """Choose which model writes compaction summaries for this service's runs.

        ``session`` gives every run its own model, which always fits its own
        history; ``opencode`` leaves OpenCode's configuration alone; a model
        ID makes that model write every summary. Applies from OpenCode's next
        start.
        """
        if not isinstance(value, str) or not value.strip():
            return {"ok": False, "error": "compaction_model must be a string"}
        choice = value.strip()
        if choice not in {COMPACTION_SESSION, COMPACTION_OPENCODE}:
            try:
                choice = validate_model(choice)
                self.model_policy.select(choice, catalogue=await self._try_catalogue())
            except ValueError as exc:
                return {"ok": False, "error": f"compaction_model: {exc}"}
        try:
            await self._save_service_settings(compaction_model=choice)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"could not save the setting: {exc}"}
        changed = choice != self.compaction_model
        self.compaction_model = choice
        if changed:
            self._publish_state_change()
        return {"ok": True, "changed": changed, **self.service_settings()}

    async def set_opencode_database(self, value: object) -> dict[str, Any]:
        """Choose whether OpenCode shares its usual database or gets its own.

        Applies from the next service restart. Runs stay in the database they
        started in: from the other one they can be read, not continued.
        """
        choice = value.strip() if isinstance(value, str) else value
        if choice not in _DATABASES:
            return {
                "ok": False,
                "error": f"opencode_database must be {DATABASE_SHARED} or "
                f"{DATABASE_SEPARATE}",
            }
        assert isinstance(choice, str)
        try:
            await self._save_service_settings(opencode_database=choice)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"could not save the setting: {exc}"}
        changed = choice != self.opencode_database
        self.opencode_database = choice
        result = {"ok": True, "changed": changed, **self.service_settings()}
        if choice == DATABASE_SEPARATE:
            name = os.environ.get("OPENCODE_DB", _SEPARATE_DATABASE)
            result["next_step"] = (
                "sign in to the providers its runs need, in a terminal: "
                f"OPENCODE_DB={shlex.quote(name)} {shlex.quote(self.binary)} "
                "auth login --standalone"
            )
        return result

    async def set_codex(self, value: object) -> dict[str, Any]:
        """Turn runs in Codex on or off."""
        if not isinstance(value, bool):
            return {"ok": False, "error": "codex must be true or false"}
        if value:
            if not is_installed(self._codex.client.binary):
                return {
                    "ok": False,
                    "error": f"the Codex CLI ({self._codex.client.binary}) was not "
                    "found; set OPENCODE_SUBAGENTS_CODEX_BIN",
                }
            try:
                await self._codex.rate_limits()
            except (httpx.HTTPError, CodexError) as exc:
                return {
                    "ok": False,
                    "error": f"Codex is not ready ({exc}); sign in with: codex login",
                }
        elif any(
            is_codex_session(run.session_id) and run.phase in _OCCUPYING_PHASES
            for run in self._runs.values()
        ):
            return {"ok": False, "error": "runs in Codex are still active"}
        previous = self.codex_enabled
        if not value:
            # From here on Codex takes no request, so none can slip in between
            # the look at the runs and the end of the process.
            self.codex_enabled = False
        try:
            await self._save_service_settings(codex=value)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            self.codex_enabled = previous
            return {"ok": False, "error": f"could not save the setting: {exc}"}
        self.codex_enabled = value
        if not value:
            await self._codex.client.rest()
        # The model list changes with it.
        self._catalogue = None
        return {"ok": True, "changed": value != previous, **self.service_settings()}

    async def set_stall_minutes(self, value: object) -> dict[str, Any]:
        """Set how long a busy run may stay silent before it is resumed (0: never)."""
        if type(value) is not int or not 0 <= value <= MAX_STALL_MINUTES:
            return {
                "ok": False,
                "error": f"stall_minutes must be a whole number from 0 to "
                f"{MAX_STALL_MINUTES}",
            }
        try:
            await self._save_service_settings(stall_minutes=value)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"could not save the setting: {exc}"}
        changed = value != self.stall_minutes
        self.stall_minutes = value
        return {"ok": True, "changed": changed, **self.service_settings()}

    async def _try_catalogue(self) -> dict[str, frozenset[str]] | None:
        try:
            return await self.model_catalogue()
        except (httpx.HTTPError, RuntimeError, OSError, ValueError):
            return None

    async def _reserve_capacity(self) -> None:
        """Reserve one launch slot after a bounded, rotating stale-run check."""
        async with self._admission_lock:
            occupied = sum(r.phase in _OCCUPYING_PHASES for r in self._runs.values())
            if occupied + self._launching < self.max_concurrent_runs:
                self._launching += 1
                return
            candidates = sorted(
                (
                    r
                    for r in self._runs.values()
                    if r.phase in _OCCUPYING_PHASES
                    and (not r.cancel_requested or r.phase == "cancel_unconfirmed")
                    and not r.busy
                ),
                key=lambda r: (r.last_capacity_reconcile_at, r.created_at),
            )[:_ADMISSION_RECONCILE_LIMIT]
            timestamp = time.monotonic()
            for run in candidates:
                run.last_capacity_reconcile_at = timestamp

        async def reconcile(run: RunState) -> None:
            try:
                if run.phase == "cancel_unconfirmed":
                    # A previous client already asked to stop this run. Retry
                    # that request, but never release a slot without success.
                    await self.cancel(run.run_id)
                else:
                    await self._poll(run)
            except (httpx.HTTPError, ValueError, RuntimeError):
                logging.getLogger(__name__).debug(
                    "Unable to reconcile occupied run %s", run.run_id
                )

        # A *global* budget prevents a collection of slow sessions from
        # making launch admission unexpectedly take many sequential seconds.
        if candidates:
            try:
                async with asyncio.timeout(_ADMISSION_RECONCILE_TIMEOUT_S):
                    await asyncio.gather(*(reconcile(run) for run in candidates))
            except TimeoutError:
                pass  # The slot remains occupied unless reconciliation succeeded.

        async with self._admission_lock:
            occupied = sum(r.phase in _OCCUPYING_PHASES for r in self._runs.values())
            if occupied + self._launching >= self.max_concurrent_runs:
                blocked = [
                    r.run_id
                    for r in self._runs.values()
                    if r.phase == "cancel_unconfirmed"
                ]
                hint = (
                    f"; unresolved cancellations: {', '.join(blocked[:3])}"
                    if blocked
                    else ""
                )
                message = f"maximum concurrent runs reached{hint}"
                raise RuntimeError(message)
            self._launching += 1

    async def start(  # noqa: PLR0913, PLR0917 - explicit run arguments
        self,
        task: str,
        directory: Path,
        agent: str,
        wait_seconds: float,
        model: str | None = None,
        profile_use: ProfileUse | None = None,
        *,
        until: WaitUntil = "activity",
        subagents: SubagentSetting = "inherit",
        fallback_models: tuple[str, ...] | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        name = run_title(title, task)
        effective_model = await self.select_model(model)
        if fallback_models is not None:
            fallback_models = await self.check_fallback_models(fallback_models)
        in_codex = is_codex_model(effective_model)
        if in_codex:
            self._check_codex_run(agent, subagents)
        if any(is_codex_model(item) != in_codex for item in fallback_models or ()):
            message = "a run cannot fall back from OpenCode to Codex or the reverse"
            raise ValueError(message)
        started_at = asyncio.get_running_loop().time()
        await self._reserve_capacity()
        try:
            if not in_codex:
                await self._ensure_server()
            # Another orchestrator may have changed the allowlist while
            # backend startup was in progress. Recheck before session creation.
            await self.select_model(effective_model)
            if profile_use is not None:
                # A failed network request can create a native session even
                # when its response never reaches us. Keep the durable
                # reservation until an operator verifies that uncertainty.
                profile_use.creation_attempted = True
            body: dict[str, Any] = {
                "title": name,
                "location": {"directory": str(directory)},
                "agent": agent,
                "model": self._model_body(effective_model),
            }
            if in_codex:
                body["subagents"] = subagents
            elif rules := subagent_rules(subagents):
                body["permissions"] = rules
            try:
                response = await self._request("POST", "/api/session", body=body)
            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.PoolTimeout,
            ):
                # The HTTP client has not dispatched a request to OpenCode.
                # No native session was created by this failed connection.
                if profile_use is not None:
                    profile_use.creation_attempted = False
                raise
            session = _as_dict(response.json().get("data"))
            session_id = session.get("id")
            if not isinstance(session_id, str):
                message = "OpenCode session.create returned no session id"
                raise RuntimeError(message)
            run_id = f"run_{uuid.uuid4().hex[:16]}"
            if profile_use is not None:
                await asyncio.to_thread(
                    profile_use.bind,
                    run_id,
                    session_id,
                    self._store.path if self._store is not None else None,
                )
            run = RunState(
                run_id=run_id,
                session_id=session_id,
                directory=directory,
                agent=agent,
                title=name,
                task=task.strip()[:MAX_TASK_CHARS],
                model=effective_model,
                profile_use=profile_use,
                managed_profile=profile_use is not None,
                subagents=subagents,
                fallback_models=fallback_models,
                database=_CODEX_DATABASE if in_codex else self._database_in_use,
            )
            self._runs[run_id] = run
            self._session_to_run[session_id] = run_id
            # A second MCP client may discover/cancel this run before its first
            # prompt has reached OpenCode. Fence that dispatch like other controls.
            run.inflight_controls += 1
            run.controls_drained.clear()
            self._persist(run)
        finally:
            self._launching -= 1
        uncertain: Exception | None = None
        try:
            await self._post_prompt(session_id, task.strip(), "queue")
        except asyncio.CancelledError:
            # The launching call went away mid-request; OpenCode may still
            # admit the prompt. Polling settles it either way.
            run.initial_prompt_unconfirmed = "launch cancelled during dispatch"
            raise
        except Exception as exc:  # noqa: BLE001 - classify any prompt failure
            if _prompt_never_admitted(exc):
                # The session holds no task, so its profile can be released.
                # message_agent can still resend the task to this run.
                run.phase = "failed"
                run.error = (
                    f"{_PROMPT_NOT_ADMITTED} session {session_id} received no "
                    f"task: {_describe_error(exc)}"
                )
                return self._snapshot(run, 0)
            # A timeout or server error can follow admission: OpenCode
            # finishes a slow request after the client has given up. Reporting
            # "failed" here invited duplicate launches of work already running.
            uncertain = exc
            run.initial_prompt_unconfirmed = _describe_error(exc)
            run.warning = _unconfirmed_prompt_warning(run.initial_prompt_unconfirmed)
        finally:
            async with run.control_lock:
                run.inflight_controls = max(0, run.inflight_controls - 1)
                if run.inflight_controls == 0:
                    run.controls_drained.set()
                self._notify(run)
        self._record(
            run,
            "run.started",
            {"session_id": session_id, "agent": agent, "model": effective_model},
        )
        if uncertain is not None:
            self._record(
                run,
                "prompt.submission_uncertain",
                {"error_type": type(uncertain).__name__, "delivery": "queue"},
            )
        self._notify(run)
        remaining = max(
            0.0, wait_seconds - (asyncio.get_running_loop().time() - started_at)
        )
        if remaining <= 0:
            # A zero-wait launch is an acknowledgement, not a status query.
            # The caller can request a fresh snapshot with wait_agent. Skipping
            # an unnecessary initial poll removes head-of-line blocking when
            # many independent clients launch concurrently.
            return self._snapshot(run, 0)
        try:
            return await self.wait(
                run_id, wait_seconds=remaining, cursor=0, until=until
            )
        except Exception as exc:  # noqa: BLE001 - preserve run ID after prompt acceptance
            run.warning = f"initial status unavailable: {type(exc).__name__}: {exc}"
            try:
                self._notify(run)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Could not persist status warning for run %s", run.run_id
                )
            return self._snapshot(run, 0)

    def _check_codex_run(self, agent: str, subagents: SubagentSetting) -> None:
        """Refuse what a run in Codex cannot be given."""
        if not self.codex_enabled:
            message = "Codex is off; turn it on with configure_service(codex=true)"
            raise ValueError(message)
        if agent not in CODEX_AGENTS:
            message = (
                f"a Codex model runs only as {' or '.join(CODEX_AGENTS)}, not as the "
                f"OpenCode profile {agent!r}"
            )
            raise ValueError(message)
        if subagents not in CODEX_SUBAGENT_SETTINGS:
            message = "with a Codex model, subagents must be inherit, all or none"
            raise ValueError(message)

    async def _post_prompt(
        self, session_id: str, text: str, delivery: PromptDelivery
    ) -> dict[str, Any]:
        response = await self._request(
            "POST",
            f"/api/session/{session_id}/prompt",
            body={"text": text, "delivery": delivery},
            timeout=_PROMPT_TIMEOUT_S,
        )
        return _as_dict(response.json().get("data"))

    async def _interrupt_session(self, session_id: str) -> bool:
        try:
            response = await self._request(
                "POST", f"/api/session/{session_id}/interrupt"
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == _HTTP_NOT_FOUND:
                return False
            raise
        body = _as_dict(response.json())
        data = _as_dict(body.get("data")) if "data" in body else body
        return data.get("interrupted") is True

    async def _list_messages(self, session_id: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor: str | None = None
        for page in range(_MESSAGE_MAX_PAGES):
            # An opaque cursor already encodes ordering. OpenCode v2 accepts
            # limit with cursor, but rejects a redundant order parameter.
            params: dict[str, str] = (
                {"cursor": cursor, "limit": _MESSAGE_PAGE_LIMIT}
                if cursor
                else {"order": "desc", "limit": _MESSAGE_PAGE_LIMIT}
            )
            try:
                response = await self._request(
                    "GET", f"/api/session/{session_id}/message", params=params
                )
            except httpx.HTTPStatusError as exc:
                if page > 0 and exc.response.status_code == _HTTP_BAD_REQUEST:
                    # Following a trailing cursor can report InvalidCursor;
                    # keep the pages already collected.
                    break
                raise
            body = _as_dict(response.json())
            messages.extend(_as_dict(item) for item in _as_list(body.get("data")))
            cursor_body = _as_dict(body.get("cursor")).get("next")
            if not isinstance(cursor_body, str) or not cursor_body:
                break
            cursor = cursor_body
        messages.reverse()
        return messages

    async def _list_direct_children(
        self, parent_id: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """Page through child listings or report incomplete cursor coverage."""
        children: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_CHILD_PAGES_PER_PARENT):
            params = {"parentID": parent_id}
            if cursor:
                params["cursor"] = cursor
            else:
                # OpenCode v2 supports an explicit larger initial page. This
                # distinguishes exactly 50 children from truncated page 50.
                params["limit"] = str(_SESSION_LIST_PAGE_LIMIT + 1)
            try:
                response = await self._request("GET", "/api/session", params=params)
                data = _as_dict(response.json())
            except (httpx.HTTPError, ValueError):
                if children:
                    # Preserve known sessions but never claim the graph is complete.
                    return children, False
                raise
            raw = data.get("data")
            if not isinstance(raw, list):
                return children, False
            items = [_as_dict(item) for item in _as_list(raw)]
            children.extend(items)
            if is_codex_session(parent_id):
                # Codex's come all at once.
                return children, True
            next_cursor = _as_dict(data.get("cursor")).get("next")
            if not next_cursor:
                # If cursor.next is absent, only a shorter-than-requested page
                # proves the child listing was not truncated.
                requested_limit = (
                    _SESSION_LIST_PAGE_LIMIT if cursor else _SESSION_LIST_PAGE_LIMIT + 1
                )
                return children, len(items) < requested_limit
            if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                return children, False
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return children, False

    async def _refresh_children(self, run: RunState) -> bool:
        """Reuse a recent complete tree instead of walking it for each waiter."""
        async with run.child_scan_lock:
            now = time.monotonic()
            if (
                run.child_refresh_complete
                and now - run.child_refresh_at < _CHILD_DISCOVERY_TTL_S
            ):
                return True
            complete = await self._scan_children(run)
            run.child_refresh_complete = complete
            run.child_refresh_at = time.monotonic()
            return complete

    async def _scan_children(self, run: RunState) -> bool:
        """Discover all accessible descendants, failing closed on truncation."""
        queue = [run.session_id, *sorted(run.child_sessions)]
        visited: set[str] = set()
        complete = True
        changed = False
        usage_seen = False
        other_root_sessions = {
            candidate.session_id
            for candidate in self._runs.values()
            if candidate.run_id != run.run_id
        }
        while queue and len(visited) < _MAX_CHILDREN:
            parent_id = queue.pop(0)
            if parent_id in visited:
                continue
            visited.add(parent_id)
            try:
                children, parent_complete = await self._list_direct_children(parent_id)
                if not parent_complete:
                    complete = False
            except httpx.HTTPStatusError as exc:
                # A missing parent session has no discoverable descendants.
                # This is confirmed absence, not a failed traversal. Existing
                # known children remain queued and must still be checked.
                # Transport failures and other HTTP errors remain incomplete.
                if exc.response.status_code != _HTTP_NOT_FOUND:
                    complete = False
                continue
            except (httpx.HTTPError, ValueError):
                complete = False
                continue
            for child in children:
                child_id = child.get("id")
                if not isinstance(child_id, str) or child_id == run.session_id:
                    continue
                async with run.control_lock:
                    claimed_owner = self._session_to_run.get(child_id)
                    if child_id in other_root_sessions or (
                        claimed_owner is not None and claimed_owner != run.run_id
                    ):
                        complete = False
                        continue
                    if child_id not in run.child_sessions:
                        if len(run.child_sessions) >= _MAX_CHILDREN - 1:
                            complete = False
                            continue
                        run.child_sessions.add(child_id)
                        self._session_to_run[child_id] = run.run_id
                        self._record(
                            run,
                            "child.created",
                            {"session_id": child_id, "parent_id": parent_id},
                        )
                        changed = True
                    if self._observe_child(run, child_id, child):
                        changed = True
                if self._observe_usage(run, child_id, child):
                    usage_seen = True
                if child_id not in visited:
                    queue.append(child_id)
        if changed or usage_seen:
            # One durable snapshot per discovery pass, not 1 per child.
            # A 100-child graph otherwise causes 100 synchronous SQLite writes.
            async with run.control_lock:
                self._notify(run)
        return complete and not queue

    async def _poll(self, run: RunState) -> None:
        """Coalesce concurrent refreshes, retaining one fetch-and-apply task."""
        if run.pruning:
            return
        task = run.poll_task
        if task is None or task.done():
            # No await between checking and installing the shared task: other
            # callers on this loop join the exact same backend refresh.
            task = asyncio.create_task(self._poll_serial(run))
            run.poll_task = task
            task.add_done_callback(
                lambda finished: self._poll_task_finished(run, finished)
            )
        # One caller's timeout or disconnect must not cancel other waiters.
        await asyncio.shield(task)

    @staticmethod
    def _poll_task_finished(run: RunState, task: asyncio.Task[None]) -> None:
        """Collect detached poll errors and release a completed shared task."""
        if run.poll_task is task:
            run.poll_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logging.getLogger(__name__).warning(
                "Poll for %s failed after its last waiter left: %s",
                run.run_id,
                type(error).__name__,
            )

    async def _poll_serial(self, run: RunState) -> None:
        """Refresh a run without treating transient API failures as terminal."""
        # Completed output is durable across backend generations. Continue
        # polling when the session exists (for late output or warning recovery),
        # but never demote a completed run merely because the old session is gone.
        if run.phase in {"cancelled", "cancel_unconfirmed"} or self._elsewhere(run):
            return
        run.last_poll_at = asyncio.get_running_loop().time()
        if run.phase == "completed" and run.settle_polls > 0:
            # Counted here, not at the end: a poll that stops early (the
            # session is gone, or cannot be read) still uses one up.
            run.settle_polls -= 1

        (
            active_resp,
            perms_resp,
            forms_resp,
            inbox_resp,
            session_resp,
        ) = await asyncio.gather(
            self._read_active(run.session_id),
            self._request("GET", f"/api/session/{run.session_id}/permission"),
            self._request("GET", f"/api/session/{run.session_id}/form"),
            self._request("GET", f"/api/session/{run.session_id}/inbox"),
            self._request("GET", f"/api/session/{run.session_id}"),
            return_exceptions=True,
        )
        if isinstance(session_resp, BaseException):
            if isinstance(session_resp, asyncio.CancelledError):
                raise session_resp
            missing = (
                isinstance(session_resp, httpx.HTTPStatusError)
                and session_resp.response.status_code == _HTTP_NOT_FOUND
            )
            jobs = (
                await self._owned_background_jobs(run)
                if missing and run.phase != "completed"
                else None
            )
            async with run.control_lock:
                if run.cancel_requested or run.phase in {
                    "cancelled",
                    "cancel_unconfirmed",
                }:
                    return
                if missing:
                    if run.phase == "completed":
                        # A terminated predecessor may no longer expose this
                        # session; retained successful output remains valid.
                        return
                    if jobs != ():
                        self._report_missing_session_jobs(run, jobs)
                        return
                    run.phase = "failed"
                    run.error = f"session not found: {run.session_id}"
                    run.warning = None
                    run.background_jobs_pending = 0
                    # Requests belong to a session that no longer exists.
                    run.pending_permissions.clear()
                    run.pending_inputs.clear()
                    self._notify(run)
                else:
                    warning = (
                        f"session lookup unavailable: {type(session_resp).__name__}"
                    )
                    if run.warning != warning:
                        run.warning = warning
                        self._notify(run)
            return
        try:
            session_data = _as_dict(_as_dict(session_resp.json()).get("data"))
        except ValueError:
            session_data = {}
        outcome_value = session_data.get("outcome")
        outcome = outcome_value if isinstance(outcome_value, str) else None
        usage_changed = self._observe_usage(run, run.session_id, session_data)

        warnings: list[str] = []
        messages_ok = True
        try:
            messages = await self._list_messages(run.session_id)
        except (httpx.HTTPError, ValueError) as exc:
            messages = []
            messages_ok = False
            warnings.append(f"message retrieval unavailable: {type(exc).__name__}")

        active_ids: set[str] = set()
        active_known = False
        if not isinstance(active_resp, BaseException):
            try:
                raw_active = _as_dict(active_resp.json()).get("data")
                if isinstance(raw_active, dict):
                    active_ids = set(cast("dict[str, Any]", raw_active))
                    active_known = True
            except ValueError:
                pass
        if not active_known:
            warnings.append("active session status unavailable")

        if isinstance(perms_resp, BaseException):
            warnings.append("root permissions unavailable")
            pending = dict(run.pending_permissions)
        else:
            try:
                root_permissions = _as_list(_as_dict(perms_resp.json()).get("data"))
            except ValueError:
                warnings.append("root permissions unavailable")
                pending = dict(run.pending_permissions)
            else:
                pending = {}
                for item in root_permissions:
                    permission = _as_dict(item)
                    permission_id = permission.get("id")
                    if isinstance(permission_id, str):
                        pending[permission_id] = {
                            **permission,
                            "sessionID": run.session_id,
                        }

        inputs: dict[str, dict[str, Any]] = {}
        root_forms: list[Any] | None = None
        if isinstance(forms_resp, BaseException):
            if (
                isinstance(forms_resp, httpx.HTTPStatusError)
                and forms_resp.response.status_code == _HTTP_NOT_FOUND
            ):
                # The session exists (its lookup succeeded), so a 404 here
                # means this OpenCode has no form route: nothing can wait.
                root_forms = []
        else:
            try:
                root_forms = _as_list(_as_dict(forms_resp.json()).get("data"))
            except ValueError:
                root_forms = None
        if root_forms is None:
            warnings.append("root input requests unavailable")
            inputs.update(
                {
                    input_id: item
                    for input_id, item in run.pending_inputs.items()
                    if item.get("session_id") == run.session_id
                }
            )
        else:
            for raw_form in root_forms:
                entry = _pending_input(raw_form, run.session_id)
                if entry is not None:
                    inputs[entry["id"]] = entry

        last_type = messages[-1].get("type") if messages else None
        terminal_evidence = outcome in _TERMINAL_OUTCOMES or (
            messages_ok and last_type == "idle"
        )
        inbox_known = False
        inbox_count = 0
        if not isinstance(inbox_resp, BaseException):
            try:
                # A failed turn can strand a synthetic reminder (e.g. Plan
                # mode's system-reminder) in the inbox. OpenCode never
                # dispatches it on its own, so it is not pending work.
                inbox_data = _as_dict(inbox_resp.json()).get("data")
                if isinstance(inbox_data, list):
                    inbox_count = sum(
                        _as_dict(item).get("type") != "synthetic"
                        for item in _as_list(inbox_data)
                    )
                    inbox_known = True
            except ValueError:
                pass
        if not inbox_known:
            warnings.append("session inbox unavailable")

        known_child_count = len(run.child_sessions)
        if terminal_evidence and not active_ids & run.all_sessions:
            # Discover children created during the just-finished turn, even
            # if a caller looked up the tree recently while it was still busy.
            run.child_refresh_at = 0.0
        children_complete = await self._refresh_children(run)
        if not children_complete:
            warnings.append("child discovery incomplete")
        # Independent child permission queries are rate-limited to reduce
        # load when a large orchestration is watched by several clients.
        refresh_child_permissions = (
            not children_complete
            or len(run.child_sessions) != known_child_count
            or time.monotonic() - run.child_permission_refresh_at
            >= _CHILD_PERMISSION_TTL_S
        )
        permission_sem = asyncio.Semaphore(_CHILD_PERMISSION_CONCURRENCY)

        async def child_permission_list(child_id: str) -> list[Any] | None:
            try:
                response = await self._request(
                    "GET", f"/api/session/{child_id}/permission"
                )
                return _as_list(_as_dict(response.json()).get("data"))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == _HTTP_NOT_FOUND:
                    # The permission route alone may be missing. Confirm
                    # the child session itself is gone before discarding
                    # an outstanding permission request.
                    try:
                        await self._request("GET", f"/api/session/{child_id}")
                    except httpx.HTTPStatusError as missing:
                        if missing.response.status_code == _HTTP_NOT_FOUND:
                            return []
                    except httpx.HTTPError:
                        pass
                return None
            except (httpx.HTTPError, ValueError):
                return None

        async def child_form_list(child_id: str) -> list[Any] | None:
            try:
                response = await self._request("GET", f"/api/session/{child_id}/form")
                return _as_list(_as_dict(response.json()).get("data"))
            except httpx.HTTPStatusError as exc:
                # Either the child session is gone or OpenCode has no form
                # route; in both cases no form can be waiting there.
                if exc.response.status_code == _HTTP_NOT_FOUND:
                    return []
                return None
            except (httpx.HTTPError, ValueError):
                return None

        async def child_requests(
            child_id: str,
        ) -> tuple[str, list[Any] | None, list[Any] | None]:
            async with permission_sem:
                permissions, forms = await asyncio.gather(
                    child_permission_list(child_id), child_form_list(child_id)
                )
            return child_id, permissions, forms

        child_results = (
            await asyncio.gather(
                *(child_requests(child) for child in sorted(run.child_sessions))
            )
            if refresh_child_permissions
            else []
        )
        if refresh_child_permissions:
            run.child_permission_refresh_at = time.monotonic()
        else:
            # Keep known child requests visible until their next validation.
            pending.update(
                {
                    pid: item
                    for pid, item in run.pending_permissions.items()
                    if item.get("sessionID") in run.child_sessions
                }
            )
            inputs.update(
                {
                    input_id: item
                    for input_id, item in run.pending_inputs.items()
                    if item.get("session_id") in run.child_sessions
                }
            )
        for child_id, values, forms in child_results:
            if forms is None:
                warnings.append(f"child {child_id} input requests unavailable")
                inputs.update(
                    {
                        input_id: item
                        for input_id, item in run.pending_inputs.items()
                        if item.get("session_id") == child_id
                    }
                )
            else:
                for raw_form in forms:
                    entry = _pending_input(raw_form, child_id)
                    if entry is not None:
                        inputs[entry["id"]] = entry
            if values is None:
                warnings.append(f"child {child_id} permissions unavailable")
                pending.update(
                    {
                        pid: permission
                        for pid, permission in run.pending_permissions.items()
                        if permission.get("sessionID") == child_id
                    }
                )
                continue
            for item in values:
                permission = _as_dict(item)
                permission_id = permission.get("id")
                if isinstance(permission_id, str):
                    pending[permission_id] = {**permission, "sessionID": child_id}

        if len(inputs) > _MAX_PENDING_INPUTS:
            # Known requests keep their place; the rest wait for a free one.
            order = [key for key in run.pending_inputs if key in inputs]
            order += [key for key in inputs if key not in run.pending_inputs]
            warnings.append(
                f"{len(inputs)} input requests pending; showing the first "
                f"{_MAX_PENDING_INPUTS}"
            )
            inputs = {key: inputs[key] for key in order[:_MAX_PENDING_INPUTS]}

        check_background = (
            terminal_evidence
            and active_known
            and inbox_known
            and children_complete
            and not (active_ids & run.all_sessions or inbox_count or pending or inputs)
            and not (run.busy or run.cancel_requested)
        )
        jobs_pending = None
        results_due = False
        background_clear = not terminal_evidence
        if check_background:
            jobs = await self._owned_background_jobs(run)
            if jobs is None:
                warnings.append("OpenCode background job status unavailable")
            else:
                jobs_pending = len(jobs)
                results_due = bool(jobs) and not any(job.works_alone for job in jobs)
                if jobs:
                    warnings.append(
                        f"{jobs_pending} OpenCode background job(s) or notices pending"
                    )
                else:
                    # A job can be consumed while admitting a synthetic turn.
                    # Recheck foreground and let the next sweep read fresh
                    # messages if a previously visible job has just cleared.
                    active_after_jobs = await self._active_sessions(run)
                    if active_after_jobs is None:
                        warnings.append(
                            "active status after background jobs unavailable"
                        )
                    else:
                        active_ids.update(active_after_jobs)
                        background_clear = not run.background_jobs_pending

        failure = (
            _latest_turn_error(messages)
            if outcome == "failed" and messages_ok
            else None
        )
        if failure is not None and failure.message_id != run.retry_failure_id:
            await self._learn_prices(run, failure)

        async with run.control_lock:
            if run.phase in {"cancelled", "cancel_unconfirmed"}:
                return
            changed = run.background_jobs_pending != jobs_pending or usage_changed
            run.background_jobs_pending = jobs_pending
            is_active = run.session_id in active_ids or any(
                child in active_ids for child in run.child_sessions
            )
            if active_known:
                run.active_children = active_ids & run.child_sessions
            # Reason an unconfirmed initial prompt was finally judged lost.
            unadmitted_reason: str | None = None
            if run.initial_prompt_unconfirmed is not None:
                if (
                    is_active
                    or inbox_count > 0
                    or pending
                    or inputs
                    or any(message.get("type") == "user" for message in messages)
                ):
                    run.initial_prompt_unconfirmed = None
                    self._record(run, "prompt.admission_confirmed", {})
                    changed = True
                elif (
                    messages_ok
                    and active_known
                    and inbox_known
                    and children_complete
                    and not run.busy
                    and not run.cancel_requested
                    and time.time() - run.created_at
                    >= _INITIAL_PROMPT_ADMISSION_GRACE_S
                ):
                    # An idle session with no user message, long after the
                    # request ended: OpenCode did not admit the prompt.
                    unadmitted_reason = run.initial_prompt_unconfirmed
                    run.initial_prompt_unconfirmed = None
                    changed = True
                else:
                    warnings.append(
                        _unconfirmed_prompt_warning(run.initial_prompt_unconfirmed)
                    )
            warning = "; ".join(warnings) if warnings else None
            if warning != run.warning:
                run.warning = warning
                changed = True
            for permission_id in pending:
                if permission_id not in run.pending_permissions:
                    self._record(
                        run,
                        "permission.created",
                        {
                            "id": permission_id,
                            "action": pending[permission_id].get("action"),
                        },
                    )
                    changed = True
            if pending != run.pending_permissions:
                changed = True
            run.pending_permissions = pending
            if self._apply_inputs(run, inputs):
                changed = True

            fresh_idle_for_dispatch = False
            post_user_seen = run.fresh_post_user_seen
            newest_assistant = max(
                (
                    str(message.get("id"))
                    for message in messages
                    if message.get("type") == "assistant"
                ),
                default="",
            )
            growing_since = run.newest_assistant or newest_assistant
            run.newest_assistant = newest_assistant
            for message in messages:
                message_id = message.get("id")
                if not isinstance(message_id, str):
                    continue
                is_new = message_id not in run.seen_message_ids
                if is_new:
                    run.seen_message_ids.add(message_id)
                    changed = True
                message_type = message.get("type")
                timestamp = _as_dict(message.get("time")).get("created")
                # Native v2 normally returns the accepted *user message*,
                # including its exact id. A queued input may be promoted
                # later, so its user row timestamp need not match the
                # admission timestamp. Match the id first, then require an
                # idle event newer than that actual user message.
                if (
                    run.awaiting_fresh_idle
                    and run.completion_admission_confirmed
                    and run.admitted_user_message_id is not None
                ):
                    if (
                        message_type == "user"
                        and message_id == run.admitted_user_message_id
                        and isinstance(timestamp, (int, float))
                        and not isinstance(timestamp, bool)
                    ):
                        post_user_seen = True
                        if run.admitted_user_message_time != float(timestamp):
                            run.admitted_user_message_time = float(timestamp)
                            changed = True
                    elif (
                        message_type == "idle"
                        and post_user_seen
                        and isinstance(timestamp, (int, float))
                        and not isinstance(timestamp, bool)
                        and run.admitted_user_message_time is not None
                        and timestamp > run.admitted_user_message_time
                    ):
                        fresh_idle_for_dispatch = True
                # Native v2 returns millisecond creation times for admitted
                # input and session messages. Timestamps let a poll reconsider
                # an event first read while the POST was still in flight.
                # Legacy messages lacking timestamps must be newly observed.
                eligible = (
                    (
                        isinstance(timestamp, (int, float))
                        and not isinstance(timestamp, bool)
                        and timestamp >= run.latest_admission_time
                    )
                    if run.latest_admission_time is not None
                    else is_new
                )
                if (
                    run.awaiting_fresh_idle
                    and run.completion_admission_confirmed
                    and eligible
                    and message_type == "user"
                    and run.admitted_user_message_id is None
                ):
                    post_user_seen = True
                if (
                    run.awaiting_fresh_idle
                    and run.completion_admission_confirmed
                    and eligible
                    and run.admitted_user_message_id is None
                    and message_type == "idle"
                    and (
                        run.latest_admission_time is None
                        or (
                            isinstance(timestamp, (int, float))
                            and timestamp > run.latest_admission_time
                        )
                    )
                    and post_user_seen
                ):
                    fresh_idle_for_dispatch = True
                if message_type == "assistant":
                    if is_new:
                        run.assistant_steps += 1
                    tool_events = _tool_events_from_message(message)
                    if in_codex := is_codex_session(run.session_id):
                        # A turn is one growing message there, with any number
                        # of calls: stay well within the states that are kept.
                        tool_events = tool_events[-_MAX_TOOL_STATES // 2 :]
                    for tool_event in tool_events:
                        call_id = tool_event.get("call_id")
                        if not isinstance(call_id, str):
                            if is_new:
                                self._record(run, "tool", tool_event)
                                changed = True
                            continue
                        tool_key = f"{message_id}:{call_id}"
                        tool_status = str(tool_event.get("status"))
                        old_status = run.tool_states.get(tool_key)
                        if in_codex and old_status is None and not is_new:
                            if message_id < growing_since:
                                # Reported long ago, and its state since dropped.
                                continue
                            # It came with the growth of this turn.
                            self._record(run, "tool", tool_event)
                            changed = True
                        elif is_new or (
                            old_status is not None and old_status != tool_status
                        ):
                            self._record(run, "tool", tool_event)
                            changed = True
                        run.tool_states[tool_key] = tool_status

                    chunks: list[str] = []
                    for raw_part in _as_list(message.get("content")):
                        part = _as_dict(raw_part)
                        if part.get("type") == "text" and isinstance(
                            part.get("text"), str
                        ):
                            chunks.append(part["text"])
                    chunk = "".join(chunks)
                    previous = run.assistant_texts.get(message_id)
                    if previous is None and not is_new:
                        # Older saved runs did not record partial message content.
                        # Establish a baseline instead of duplicating their output.
                        run.assistant_texts[message_id] = chunk
                    elif previous is not None and previous.startswith(chunk):
                        # Nothing new, or less than before: text that was still
                        # streaming when the backend stopped is not saved.
                        pass
                    else:
                        if previous is not None and chunk.startswith(previous):
                            suffix = chunk[len(previous) :]
                            continued = run.last_output_message_id == message_id
                        else:
                            suffix = chunk
                            continued = False
                        # A new message that is so far only whitespace waits
                        # for its first visible text.
                        if suffix and (continued or suffix.strip()):
                            self._record(
                                run,
                                "message.assistant",
                                {"text": suffix[:500], "updated": not is_new},
                            )
                            if continued:
                                run.result += suffix
                            else:
                                # Append only, keeping the suffix's trailing
                                # whitespace: the next poll continues after it.
                                run.result += _paragraph_break(run.result)
                                run.reply_offset = run.output_base + len(run.result)
                                run.result += suffix.lstrip()
                            if in_codex and (last := chunks[-1].lstrip()):
                                # Its one message a turn holds the narration too.
                                run.reply_offset = (
                                    run.output_base + len(run.result) - len(last)
                                )
                            run.last_output_message_id = message_id
                            if len(run.result) > _MAX_RETAINED_OUTPUT_CHARS:
                                dropped = len(run.result) - _MAX_RETAINED_OUTPUT_CHARS
                                run.result = run.result[dropped:]
                                run.output_base += dropped
                            changed = True
                        run.assistant_texts[message_id] = chunk
                elif message_type == "idle" and is_new:
                    self._record(run, "turn.idle", {"outcome": message.get("outcome")})
                    changed = True
                elif (
                    message_type == "compaction"
                    and message.get("status") in {"completed", "failed"}
                    and message_id not in run.compaction_ids
                ):
                    run.compaction_ids.add(message_id)
                    created = _message_created_ms(message)
                    # One counted before a restart, its ID since dropped.
                    # Strictly older: the newest counted ID is always among the
                    # saved ones (IDs sort by time), so equal times are told
                    # apart by ID.
                    counted = (
                        created is not None and created < run.compaction_counted_until
                    )
                    if not counted:
                        if created is not None:
                            run.compaction_counted_until = created
                        if not run.compaction_baseline:
                            self._observe_compaction(run, message)
                        elif message.get("status") == "completed":
                            run.compactions += 1
                    changed = True
            if messages_ok:
                run.compaction_baseline = False

            if messages and len(run.seen_message_ids) > _MAX_SEEN_MESSAGES:
                recent_ids: set[str] = set()
                for message in messages:
                    message_id = message.get("id")
                    if isinstance(message_id, str):
                        recent_ids.add(message_id)
                run.seen_message_ids.clear()
                run.seen_message_ids.update(recent_ids)
                run.assistant_texts = {
                    key: value
                    for key, value in run.assistant_texts.items()
                    if key in recent_ids
                }
                run.tool_states = {
                    key: value
                    for key, value in run.tool_states.items()
                    if key.partition(":")[0] in recent_ids
                }
            if len(run.assistant_texts) > _MAX_TRACKED_MESSAGE_PARTS:
                retained = set(list(run.assistant_texts)[-_MAX_TRACKED_MESSAGE_PARTS:])
                run.assistant_texts = {
                    key: value
                    for key, value in run.assistant_texts.items()
                    if key in retained
                }
                run.tool_states = {
                    key: value
                    for key, value in run.tool_states.items()
                    if key.partition(":")[0] in retained
                }
            if len(run.tool_states) > _MAX_TOOL_STATES:
                run.tool_states = dict(
                    list(run.tool_states.items())[-_MAX_TOOL_STATES:]
                )

            if post_user_seen != run.fresh_post_user_seen:
                run.fresh_post_user_seen = post_user_seen
                changed = True
            if fresh_idle_for_dispatch and not run.fresh_idle_seen:
                run.fresh_idle_seen = True
                changed = True
            next_phase = run.phase
            if run.cancel_requested:
                if run.phase in _LIVE_PHASES:
                    next_phase = "running"
            elif run.pending_permissions:
                next_phase = "needs_permission"
            elif run.pending_inputs:
                next_phase = "needs_input"
            elif (
                run.busy
                or is_active
                or inbox_count > 0
                or (run.awaiting_fresh_idle and not run.fresh_idle_seen)
            ):
                next_phase = "running"
            elif (
                active_known and inbox_known and children_complete and background_clear
            ):
                if run.awaiting_fresh_idle:
                    run.awaiting_fresh_idle = False
                    run.fresh_post_user_seen = False
                    run.fresh_idle_seen = False
                    run.completion_admission_confirmed = False
                    run.latest_admission_time = None
                    run.admitted_user_message_id = None
                    run.admitted_user_message_time = None
                    changed = True
                if outcome == "failed":
                    before = self._retry_signature(run)
                    recovering = self._plan_retry(run, failure)
                    next_phase = "running" if recovering else "failed"
                    if self._retry_signature(run) != before:
                        changed = True
                elif outcome in {"cancelled", "interrupted"}:
                    next_phase = "interrupted"
                elif (
                    not messages_ok
                    and outcome == "succeeded"
                    and run.phase != "completed"
                    and run.unread_completions < _COMPLETION_READ_ATTEMPTS
                ):
                    # The final text is not read yet; completing now would
                    # keep whatever was last seen.
                    run.unread_completions += 1
                elif outcome == "succeeded" or (messages_ok and last_type == "idle"):
                    next_phase = "completed"
                    if run.retry_history or run.retry_failure_id is not None:
                        self._record(
                            run,
                            "turn.retry_recovered",
                            {"attempts": run.retry_attempts},
                        )
                        self._reset_retry(run)
                        changed = True
                elif unadmitted_reason is not None:
                    next_phase = "failed"
            elif terminal_evidence and (run.phase in _LIVE_PHASES or jobs_pending):
                next_phase = "running"

            if messages_ok:
                signature = _progress_signature(messages)
                if signature != run.progress_signature:
                    run.progress_signature = signature
                    run.last_progress_at = time.time()
            if next_phase == "running":
                # A failed read says nothing about progress; skip this poll.
                if messages_ok:
                    cause: _QuietCause | None = None
                    if is_active:
                        cause = None if _compacting(messages) else "frozen"
                    elif not (active_known and inbox_known and children_complete):
                        pass
                    elif inbox_count or (last_type == "idle" and results_due):
                        cause = "waiting"
                    elif (
                        last_type not in {None, "idle"}
                        and run.initial_prompt_unconfirmed is None
                    ):
                        cause = "dropped"
                    changed = self._check_stall(run, cause) or changed
            else:
                run.quiet_cause = None
                if run.stalled:
                    run.stalled = False
                    changed = True
            if messages_ok:
                run.unread_completions = 0
                if next_phase == "completed":
                    flag = _reply_flag(
                        _final_reply(messages), compacted=run.compactions > 0
                    )
                    if flag != run.reply_flag:
                        run.reply_flag = flag
                        if flag is not None:
                            self._record(run, "reply.flagged", {"flag": flag})
                        changed = True
            if next_phase != run.phase:
                if next_phase == "completed":
                    run.settle_polls = _COMPLETION_SETTLE_POLLS
                run.phase = next_phase
                changed = True
            if next_phase != "failed":
                error = None
            elif outcome == "failed":
                error = (
                    _turn_failure(messages, self._free_models)
                    or "session outcome: failed"
                )
                if run.retry_history:
                    error += (
                        " Automatic recovery: " + "; ".join(run.retry_history) + "."
                    )
            elif unadmitted_reason is not None:
                error = (
                    f"{_PROMPT_NOT_ADMITTED} session {run.session_id} showed no "
                    f"task within {_INITIAL_PROMPT_ADMISSION_GRACE_S:.0f} s "
                    f"({unadmitted_reason})"
                )
            else:
                # A run that is still failed for another reason keeps it,
                # rather than claiming a native outcome the session never had.
                error = run.error or "session outcome: failed"
            if run.error != error:
                run.error = error
                changed = True
            if changed:
                self._notify(run)

    # -- recovery from transient provider errors --------------------------

    def _check_stall(self, run: RunState, cause: _QuietCause | None) -> bool:
        """Resume or flag a busy run that makes no progress; True if changed.

        Called under the run's control lock, with why the run may be stuck.
        """
        now = time.monotonic()
        if cause is None:
            run.quiet_cause = None
        elif run.quiet_cause is None or run.quiet_cause[0] != cause:
            run.quiet_cause = (cause, now)
        was = run.stalled
        if (
            cause is None
            or self._stall_excluded(run, cause)
            or not self._quiet_long_enough(run, cause)
        ):
            run.stalled = False
            return was
        if run.stalled or (run.stall_task is not None and not run.stall_task.done()):
            return False
        spent = run.stall_recoveries >= _STALL_RECOVERY_LIMIT
        if cause == "waiting" or (cause == "dropped" and spent):
            # Another prompt would not help: OpenCode has work it is not taking
            # up, or has dropped the turns that earlier prompts started.
            run.stalled = True
            return True
        if spent:
            # Recoveries are used up: flag the run once a look at its
            # background jobs shows nothing it owns is still working.
            run.stall_task = asyncio.create_task(
                self._recover_stall(run, run.progress_signature, cause, flag_only=True),
                name=f"subagents-stall-{run.run_id}",
            )
            return False
        run.stall_recoveries += 1
        self._record(
            run,
            "stall.recovering",
            {
                "quiet_s": round(_quiet_seconds(run)),
                "attempt": run.stall_recoveries,
                "cause": cause,
            },
        )
        run.stall_task = asyncio.create_task(
            self._recover_stall(run, run.progress_signature, cause),
            name=f"subagents-stall-{run.run_id}",
        )
        return True

    def _quiet_long_enough(self, run: RunState, cause: _QuietCause) -> bool:
        """Whether the run has been quiet for as long as ``cause`` calls for.

        What only shows that nothing is running must also have held all that
        time: it is true for a moment between two turns, and while a restarted
        OpenCode takes its sessions up again.
        """
        limit = self.stall_minutes * 60.0
        quiet = _quiet_seconds(run)
        if cause == "frozen":
            return quiet >= limit
        if cause == "dropped":
            limit = min(limit, _DROPPED_TURN_S)
        since = run.quiet_cause[1] if run.quiet_cause else time.monotonic()
        return min(quiet, time.monotonic() - since) >= limit

    def _stall_excluded(self, run: RunState, cause: _QuietCause) -> bool:
        """Whether recovery is off or something else explains a quiet run.

        Tools, subagents and jobs explain it only while OpenCode runs the
        turn. A dropped one leaves them marked as running for ever.
        """
        return bool(
            self.stall_minutes <= 0
            or run.cancel_requested
            or run.retry_due_at is not None
            or run.pending_permissions
            or run.pending_inputs
            or (
                cause == "frozen"
                and (
                    run.background_jobs_pending
                    or run.active_children
                    or _latest_tool_running(run.tool_states)
                )
            )
        )

    async def _recover_stall(
        self,
        run: RunState,
        signature: tuple[object, ...],
        cause: _QuietCause,
        *,
        flag_only: bool = False,
    ) -> None:
        """Interrupt a frozen turn and ask the agent to carry on.

        A dropped turn has nothing to interrupt, and background jobs it left
        behind may still be of use, so the agent is only asked.

        With ``flag_only`` (recoveries used up) the run is flagged ``stalled``
        instead. An interrupt that went out counts against the run's two
        recoveries even when the continuation after it failed or its fate is
        unknown; only a resend that was refused before anything was sent is
        refunded. The state is checked under the lock, then the lock is
        released for the send; an operator action in that short gap (turning
        recovery off, say) can still meet one resend, as a user's interrupt
        sent at the same moment would.
        """
        # An active poll does not list background jobs; look now. Unknown is
        # treated as busy; a finished job waits for the turn, not the reverse.
        jobs = () if cause == "dropped" else await self._owned_background_jobs(run)
        async with run.control_lock:
            # A poll may have found work or progress during the lookup. The
            # quiet period is checked only for the flag: announcing a resend
            # is itself recorded as activity.
            if (
                self._stall_excluded(run, cause)
                or run.quiet_cause is None
                or run.quiet_cause[0] != cause
                or run.phase != "running"
                or run.progress_signature != signature
                or run.inflight_controls
                or jobs is None
                or any(job.status == "running" for job in jobs)
                or (flag_only and not self._quiet_long_enough(run, cause))
            ):
                # The run moved on, or someone else acted, since the check.
                # Recorded as activity, so the quiet period starts again.
                if flag_only:
                    self._record(run, "stall.flag_deferred", {})
                else:
                    run.stall_recoveries = max(0, run.stall_recoveries - 1)
                    self._record(run, "stall.recovery_skipped", {})
                self._notify(run)
                return
            if flag_only:
                # Not recorded as activity, which would end the quiet period.
                run.stalled = True
                self._notify(run)
                return
        refused = False
        try:
            result = await self._message_serial(
                run.run_id,
                *(
                    (_DROPPED_TURN_PROMPT, "steer")
                    if cause == "dropped"
                    else (_STALL_PROMPT, "interrupt")
                ),
            )
            refused = result.get("ok") is not True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - recovery must not crash the poll
            # The interrupt, or even the prompt, may have reached OpenCode.
            result = {"ok": False, "error": _describe_error(exc)}
        async with run.control_lock:
            if result.get("ok") is True:
                self._record(run, "stall.resumed", {"attempt": run.stall_recoveries})
            else:
                if refused:
                    run.stall_recoveries = max(0, run.stall_recoveries - 1)
                self._record(
                    run,
                    "stall.recovery_failed",
                    {"error": str(result.get("error")), "refunded": refused},
                )
            self._notify(run)

    def _observe_compaction(self, run: RunState, message: dict[str, Any]) -> None:
        """Count a finished compaction and check who wrote its summary."""
        status = str(message.get("status"))
        written_by = _model_ref(message.get("model"))
        if status == "completed":
            run.compactions += 1
            run.compaction_steps = [*run.compaction_steps, run.assistant_steps][-8:]
            recent = run.compaction_steps[-_COMPACTION_LOOP_COUNT:]
            if (
                not run.compaction_loop
                # A whole turn is one step there, however much happens in it.
                and not is_codex_session(run.session_id)
                and len(recent) == _COMPACTION_LOOP_COUNT
                and recent[-1] - recent[0] <= _COMPACTION_LOOP_STEPS
            ):
                run.compaction_loop = True
                self._record(
                    run,
                    "compaction.loop",
                    {
                        "compactions": run.compactions,
                        "within_steps": recent[-1] - recent[0],
                    },
                )
        self._record(
            run,
            "compaction",
            {
                "status": status,
                "reason": message.get("reason"),
                "model": written_by,
                "count": run.compactions,
            },
        )
        expected = self._effective_model(run).partition("#")[0]
        created = _as_dict(message.get("time")).get("created")
        if (
            self._backend_compaction_model != COMPACTION_SESSION
            or written_by is None
            or not _finite_number(created)
            or float(created) / 1000 < self._backend_started_at
        ):
            return
        if written_by.partition("#")[0] == expected:
            self.compaction_mismatch = None
        else:
            # OpenCode did not fall back to the session's model as expected.
            self.compaction_mismatch = (
                f"run {run.run_id} was compacted by {written_by}, not its own "
                f"model {expected}"
            )
            logging.getLogger(__name__).warning(
                "Compaction model override ineffective: %s", self.compaction_mismatch
            )

    @staticmethod
    def _retry_signature(run: RunState) -> tuple[object, ...]:
        return (
            run.retry_due_at,
            run.retry_attempts,
            run.retry_failure_id,
            len(run.retry_history),
            run.retry_fallback_used,
        )

    def _effective_model(self, run: RunState) -> str:
        return run.model or self.model_policy.default

    def _reset_retry(self, run: RunState) -> None:
        """Forget the current series of retries and stop any pending one."""
        task = run.retry_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        run.retry_task = None
        run.retry_due_at = None
        run.retry_kind = None
        run.retry_reason = None
        run.retry_attempts = 0
        run.retry_waited_s = 0.0
        run.retry_failure_id = None
        run.retry_fallback_used = False
        run.retry_history = []

    def _plan_retry(self, run: RunState, failure: _TurnError | None) -> bool:
        """Decide whether a failed turn is recovered by the MCP itself.

        Called under the run's control lock when a poll finds the session's
        latest turn failed. True keeps the run ``running``: a retry or a
        fallback switch is scheduled, or was already and is still pending.
        """
        if failure is None or run.cancel_requested or self._closing:
            return False
        if run.retry_due_at is not None:
            if failure.message_id == run.retry_failure_id:
                self._ensure_retry_task(run)
                return True
            # A newer turn failed while one was pending: plan afresh.
            self._reset_retry_pending(run)
        elif failure.message_id == run.retry_failure_id:
            return False  # already answered; the run ends as failed
        run.retry_failure_id = failure.message_id
        # A quota or routing failure is not waited out, even when its HTTP
        # status (503, say) would otherwise be retried, if another model can
        # take over.
        if failure.switchable and self._fallback_candidates(run, failure):
            return self._plan_fallback(
                run, failure, "waiting will not help", time.time()
            )
        if not failure.transient:
            if run.retry_history:
                run.retry_history.append(f"not retried further ({failure.label})")
            return False
        now = time.time()
        attempt = run.retry_attempts + 1
        retry_after = failure.retry_after_s
        exhausted: str | None = None
        due = now
        delay = 0.0
        if attempt > _RETRY_MAX_ATTEMPTS:
            exhausted = f"{_RETRY_MAX_ATTEMPTS} retries used"
        elif retry_after is not None and retry_after > _RETRY_MAX_DELAY_S:
            exhausted = (
                f"provider asked for {retry_after:.0f} s, over the "
                f"{_RETRY_MAX_DELAY_S:.0f} s limit"
            )
        else:
            if retry_after is not None:
                base = max(now, (failure.created_s or now) + retry_after)
            else:
                base = now + _RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S)) - 1]
            model = self._effective_model(run)
            if failure.rate_limited:
                # Other runs on this model wait out the same quiet period.
                self._model_cooldowns[model] = max(
                    self._model_cooldowns.get(model, 0.0), base
                )
            base = max(base, self._model_cooldowns.get(model, 0.0))
            due = base + random.uniform(*_RETRY_JITTER_S)  # noqa: S311
            delay = due - now
            if run.retry_waited_s + delay > _RETRY_TOTAL_WAIT_S:
                exhausted = f"over {_RETRY_TOTAL_WAIT_S:.0f} s of waiting"
        if exhausted is not None:
            run.retry_history.append(f"retries exhausted ({exhausted})")
            if run.retry_fallback_used or not self._fallback_candidates(run, failure):
                return False
            return self._plan_fallback(run, failure, exhausted, now)
        run.retry_attempts = attempt
        run.retry_waited_s += delay
        run.retry_kind = "retry"
        run.retry_reason = failure.label
        run.retry_due_at = due
        run.retry_history.append(
            f"retry {attempt} after {delay:.0f} s ({failure.label})"
        )
        self._record(
            run,
            "turn.retry",
            {
                "attempt": attempt,
                "delay_s": round(delay, 1),
                "retry_at": round(due, 3),
                "reason": failure.label,
            },
        )
        del run.retry_history[:-_MAX_RETRY_HISTORY]
        self._ensure_retry_task(run)
        return True

    async def check_fallback_models(self, models: tuple[str, ...]) -> tuple[str, ...]:
        """Validate a run's own fallback chain; raise ``ValueError`` if unusable."""
        if len(models) > _MAX_RUN_FALLBACKS:
            message = f"at most {_MAX_RUN_FALLBACKS} fallback models"
            raise ValueError(message)
        checked: list[str] = []
        for item in models:
            model = await self.select_model(item)
            if model not in checked:
                checked.append(model)
        return tuple(checked)

    def _fallback_chain(self, run: RunState) -> tuple[str, ...]:
        """The run's fallback models, as far as its session can use them."""
        chain = (
            run.fallback_models
            if run.fallback_models is not None
            else self.model_policy.fallbacks
        )
        in_codex = is_codex_session(run.session_id)
        return tuple(item for item in chain if is_codex_model(item) == in_codex)

    def _fallback_candidates(self, run: RunState, failure: _TurnError) -> list[str]:
        """Models this run may still switch to after ``failure``, in order.

        Leaves out what has failed in this run, now or before an earlier
        switch, so a chain that lists the starting model does not go back to it.
        """
        if run.fallbacks_used >= MAX_FALLBACKS_PER_RUN:
            return []
        ruled_out = run.fallback_ruled_out | self._ruled_out_by(run, failure)

        def usable(item: str) -> bool:
            model = item.partition("#")[0]
            provider = f"{model.partition('/')[0]}/"
            if model in ruled_out or provider in ruled_out:
                return False
            spent = f"{provider}{_PAID_MODELS}" in ruled_out
            return not spent or model in self._free_models

        return [item for item in self._fallback_chain(run) if usable(item)]

    def _ruled_out_by(self, run: RunState, failure: _TurnError) -> set[str]:
        """What ``failure`` of the run's current model rules out as a fallback.

        The model in any variant; after a used-up quota also the provider's
        other paid models, which share it (a free model has a limit of its
        own); after a routing failure the whole provider.
        """
        model = self._effective_model(run).partition("#")[0]
        provider = f"{model.partition('/')[0]}/"
        if failure.quota_spent:
            if model in self._free_models:
                return {model}
            return {model, f"{provider}{_PAID_MODELS}"}
        if failure.switchable:
            return {model, provider}
        return {model}

    async def _learn_prices(self, run: RunState, failure: _TurnError) -> None:
        """Read the model list if a used-up quota makes free models matter.

        That quota may also have run out before an earlier switch. The list is
        cached for a short while; a stale one is read again.
        """
        spent = set(run.fallback_ruled_out)
        if failure.quota_spent:
            provider = self._effective_model(run).partition("/")[0]
            spent.add(f"{provider}/{_PAID_MODELS}")
        if not any(
            f"{item.partition('/')[0]}/{_PAID_MODELS}" in spent
            for item in self._fallback_chain(run)
        ):
            return
        try:
            await self.model_catalogue()
        except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
            # Without current prices all models count as paid.
            self._free_models = frozenset()
            logging.getLogger(__name__).warning(
                "model prices unavailable: %s", _describe_error(exc)
            )

    def _plan_fallback(
        self, run: RunState, failure: _TurnError, why: str, now: float
    ) -> bool:
        run.retry_kind = "fallback"
        run.retry_reason = f"{failure.label}; {why}"
        run.retry_due_at = now
        self._record(
            run,
            "turn.fallback_planned",
            {"model": self._effective_model(run), "reason": run.retry_reason},
        )
        del run.retry_history[:-_MAX_RETRY_HISTORY]
        self._ensure_retry_task(run)
        return True

    def _reset_retry_pending(self, run: RunState) -> None:
        """Drop the scheduled retry but keep the series' counters."""
        task = run.retry_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        run.retry_task = None
        run.retry_due_at = None
        run.retry_kind = None
        run.retry_reason = None

    def _ensure_retry_task(self, run: RunState) -> None:
        task = run.retry_task
        if task is not None and not task.done():
            return
        failure_id = run.retry_failure_id
        if failure_id is None:
            return
        run.retry_task = asyncio.create_task(
            self._retry_after_wait(run, failure_id),
            name=f"subagents-retry-{run.run_id}",
        )

    async def _retry_after_wait(self, run: RunState, failure_id: str) -> None:
        """Wait out the delay, then resume the run's session."""
        try:
            while run.retry_due_at is not None:
                floor = run.retry_due_at
                if run.retry_kind == "retry":
                    floor = max(
                        floor,
                        self._model_cooldowns.get(self._effective_model(run), 0.0),
                    )
                remaining = floor - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(remaining, 30.0))
            await self._dispatch_retry(run, failure_id)
        except asyncio.CancelledError:
            # Restart or cancellation: the saved state decides what happens next.
            raise
        except Exception as exc:  # noqa: BLE001 - the run must not stay "running"
            logging.getLogger(__name__).warning(
                "Automatic retry for %s failed: %s", run.run_id, _describe_error(exc)
            )
            await self._abandon_retry(
                run, failure_id, f"continuation not sent ({_describe_error(exc)})"
            )

    async def _abandon_retry(self, run: RunState, failure_id: str, reason: str) -> None:
        """End a scheduled recovery that could not be carried out."""
        async with run.control_lock:
            if run.retry_failure_id != failure_id or run.retry_due_at is None:
                return
            self._reset_retry_pending(run)
            run.retry_history.append(reason)
            self._record(run, "turn.retry_abandoned", {"reason": reason})
            if not run.cancel_requested and run.phase == "running":
                run.phase = "failed"
                run.error = f"Automatic recovery stopped: {reason}."
            self._notify(run)

    async def _dispatch_retry(self, run: RunState, failure_id: str) -> None:
        """Send the continuation, after a fallback switch when one is planned."""
        async with run.control_lock:
            if (
                run.retry_failure_id != failure_id
                or run.retry_due_at is None
                or run.cancel_requested
                or run.pruning
            ):
                return
            kind = run.retry_kind
            run.retry_sending = True
        try:
            try:
                messages = await self._list_messages(run.session_id)
            except (httpx.HTTPError, ValueError):
                # Cannot confirm the failure is still the latest state; look
                # again shortly rather than risk a second continuation.
                async with run.control_lock:
                    if run.retry_failure_id == failure_id:
                        run.retry_due_at = time.time() + _RETRY_BACKOFF_S[0]
                        run.retry_task = None
                return
            current = _latest_turn_error(messages)
            if current is None or current.message_id != failure_id:
                async with run.control_lock:
                    if run.retry_failure_id == failure_id:
                        self._record(run, "turn.retry_superseded", {})
                        self._reset_retry_pending(run)
                        self._notify(run)
                return
            if kind == "fallback":
                switched = await self._switch_to_fallback(run, current)
                if switched is None:
                    await self._abandon_retry(
                        run, failure_id, "no fallback model could be selected"
                    )
                    return
            async with run.control_lock:
                self._record(
                    run,
                    "turn.retry_sending",
                    {"kind": kind, "attempt": run.retry_attempts},
                )
            result = await self._message_serial(
                run.run_id, _RETRY_CONTINUATION_PROMPT, "queue"
            )
            if result.get("ok") is not True:
                await self._abandon_retry(
                    run,
                    failure_id,
                    f"continuation refused ({result.get('error', 'unknown')})",
                )
                return
            async with run.control_lock:
                if run.retry_failure_id == failure_id:
                    self._reset_retry_pending(run)
                    self._notify(run)
        finally:
            run.retry_sending = False

    async def _switch_to_fallback(
        self, run: RunState, failure: _TurnError
    ) -> str | None:
        """Switch to the first allowed fallback model that has not failed.

        Each attempt is charged before it is sent, so the saved budget never
        lags behind the session's model. It is refunded only when the switch
        certainly did not happen: a lost response may hide one that did.
        """
        current = self._effective_model(run)
        await self._learn_prices(run, failure)
        candidates = self._fallback_candidates(run, failure)
        run.fallback_ruled_out |= self._ruled_out_by(run, failure)
        for candidate in candidates:
            if run.fallbacks_used >= MAX_FALLBACKS_PER_RUN:
                break
            run.fallbacks_used += 1
            try:
                await self.switch_run_model(run.run_id, candidate)
            except (ValueError, httpx.HTTPError) as exc:
                if _certainly_not_applied(exc):
                    run.fallbacks_used -= 1
                self._record(
                    run,
                    "turn.fallback_refused",
                    {"model": candidate, "error": _describe_error(exc)[:200]},
                )
                continue
            run.retry_fallback_used = True
            run.retry_history.append(f"switched to fallback model {candidate}")
            self._record(
                run,
                "turn.fallback",
                {"from": current, "to": candidate, "reason": failure.label},
            )
            return candidate
        return None

    def _observe_child(
        self, run: RunState, session_id: str, session: dict[str, Any]
    ) -> bool:
        """Keep a child's summary; True when something worth saving changed.

        ``updated_at`` moves on every step a busy child takes, so on its own it
        is kept in memory but does not cause a write.
        """
        summary = child_summary(session)
        previous = run.child_info.get(session_id)
        run.child_info[session_id] = summary
        if previous is None:
            return True
        if previous["status"] == "running" and summary["status"] != "running":
            self._record(
                run,
                "child.ended",
                {
                    "session_id": session_id,
                    "status": summary["status"],
                    "agent": summary["agent"],
                },
            )
        return {**previous, "updated_at": None} != {**summary, "updated_at": None}

    def _observe_usage(
        self, run: RunState, session_id: str, session: dict[str, Any]
    ) -> bool:
        """Record a session's running totals; True when they changed.

        The change since the previous reading goes to the per-model ledger. A
        session met for the first time long after its creation (a run from
        before usage was recorded, or an old child) only sets a baseline, so
        its past is not counted as happening now.
        """
        reading = parse_session_usage(session)
        if reading is None:
            return False
        now = time.time()
        model = reading.model or (run.model or "unknown").partition("#")[0]
        current: list[Any] = [model, *reading.tokens, reading.cost]
        previous = run.usage_sessions.get(session_id)
        if previous is None:
            fresh = (
                reading.created_s is not None
                and now - reading.created_s < _USAGE_FRESH_SESSION_S
            )
            before = [0] * 5 if fresh else list(reading.tokens)
            before_cost = 0.0 if fresh else reading.cost
        else:
            before = [int(value) for value in previous[1:6]]
            before_cost = float(previous[6])
            if previous == current:
                return False
        # A total that went down (a revert) credits nothing for that part.
        delta = tuple(
            max(0, new - old) for new, old in zip(reading.tokens, before, strict=True)
        )
        self._usage.add(model, now, delta, max(0.0, reading.cost - before_cost))
        run.usage_sessions[session_id] = current
        return True

    def _report_missing_session_jobs(
        self, run: RunState, jobs: tuple[_BackgroundJob, ...] | None
    ) -> None:
        """Keep known work observable even after its root session disappears."""
        count = len(jobs) if jobs is not None else None
        warning = (
            f"session missing; {count} OpenCode background job(s) or notices pending"
            if count is not None
            else "session missing; OpenCode background job status unavailable"
        )
        if run.background_jobs_pending != count or run.warning != warning:
            run.background_jobs_pending = count
            run.warning = warning
            self._notify(run)

    def _apply_inputs(self, run: RunState, inputs: dict[str, dict[str, Any]]) -> bool:
        """Adopt freshly polled inputs under the control lock; True if changed."""
        horizon = time.monotonic() - _SETTLED_INPUT_MEMORY_S
        run.settled_inputs = {
            input_id: settled_at
            for input_id, settled_at in run.settled_inputs.items()
            if settled_at > horizon
        }
        # A poll that was already fetching when this service settled an
        # input can still list it; it must not come back as a new request.
        inputs = {
            input_id: item
            for input_id, item in inputs.items()
            if input_id not in run.settled_inputs
        }
        changed = inputs != run.pending_inputs
        for input_id, item in inputs.items():
            if input_id not in run.pending_inputs:
                self._record(
                    run,
                    "input.requested",
                    {
                        "id": input_id,
                        "kind": item.get("kind"),
                        "session_id": item.get("session_id"),
                    },
                )
        for input_id in run.pending_inputs.keys() - inputs.keys():
            # An answer in flight records its own outcome when it returns.
            if input_id not in run.answering:
                self._record(
                    run,
                    "input.resolved",
                    {"id": input_id, "outcome": "no_longer_pending"},
                )
        run.pending_inputs = inputs
        return changed

    def _settle_input(self, run: RunState, input_id: str, outcome: str) -> None:
        """Forget an input this service saw settled; the caller holds the lock."""
        run.pending_inputs.pop(input_id, None)
        run.settled_inputs[input_id] = time.monotonic()
        run.child_permission_refresh_at = 0.0
        self._record(run, "input.resolved", {"id": input_id, "outcome": outcome})

    async def _bounded_poll(self, run: RunState, budget: float) -> bool:
        """Limit caller wait, without cancelling a shared background refresh."""
        try:
            async with asyncio.timeout(max(0.001, budget)):
                await self._poll(run)
        except TimeoutError:
            return False
        return True

    def _refresh_pending_snapshot(self, run: RunState, cursor: int) -> dict[str, Any]:
        """Report a still-running refresh without losing the durable snapshot."""
        payload = self._snapshot(run, cursor)
        previous = payload.get("warning")
        prefix = f"{previous}; " if previous else ""
        payload["warning"] = f"{prefix}status refresh still in progress; poll again"
        return payload

    async def wait(
        self,
        run_id: str,
        *,
        wait_seconds: float = 42.0,
        cursor: int | None = None,
        until: WaitUntil = "activity",
    ) -> dict[str, Any]:
        """Wait up to the caller's budget, even when backend status I/O stalls."""
        run = self._require_run(run_id)
        cursor = 0 if cursor is None else max(0, cursor)
        now = asyncio.get_running_loop().time()
        deadline = now + max(0.0, wait_seconds)
        if until == "attention":
            if wait_seconds <= 0:
                return {**self._snapshot(run, cursor), "wait_reason": "snapshot"}
            return await self._wait_for_attention(run, cursor, deadline)
        initial_budget = (
            min(wait_seconds, _POLL_REFRESH_TIMEOUT_S)
            if wait_seconds > 0
            else _POLL_IMMEDIATE_TIMEOUT_S
        )
        if not await self._bounded_poll(run, initial_budget):
            return self._refresh_pending_snapshot(run, cursor)
        if run.phase != "running" or wait_seconds <= 0:
            return self._snapshot(run, cursor)
        # Polls also notify for internal bookkeeping (a newly seen user echo,
        # an assistant message without text yet, fence flags). Waking the
        # caller for those returns an identical snapshot, so only return when
        # something the caller can observe has changed.
        observed = _observable_state(run)
        observed_generation = run.change_generation
        loop = asyncio.get_running_loop()
        while run.phase == "running" and not self._closing:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if run.change_generation != observed_generation:
                if _observable_state(run) != observed:
                    return self._snapshot(run, cursor)
                observed_generation = run.change_generation
            run.changed.clear()
            if run.change_generation != observed_generation:
                continue
            # Sleep until the run changes or its next refresh is due. A
            # refresh by the monitor or another waiter postpones this one.
            due = run.last_poll_at + _ACTIVITY_POLL_S - loop.time()
            try:
                await asyncio.wait_for(
                    run.changed.wait(), timeout=min(remaining, max(due, 0.0))
                )
                continue
            except TimeoutError:
                pass
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if loop.time() < run.last_poll_at + _ACTIVITY_POLL_S:
                continue
            # Count the attempt even if no refresh starts (a run being pruned
            # skips it), so this loop cannot spin.
            run.last_poll_at = max(run.last_poll_at, loop.time())
            if not await self._bounded_poll(
                run, min(remaining, _POLL_REFRESH_TIMEOUT_S)
            ):
                return self._refresh_pending_snapshot(run, cursor)
        return self._snapshot(run, cursor)

    async def _wait_for_attention(
        self, run: RunState, cursor: int, deadline: float
    ) -> dict[str, Any]:
        """Wait for a decision or outcome without polling alongside the monitor."""
        loop = asyncio.get_running_loop()
        refresh_warning = None
        while run.phase == "running" and not self._closing:
            generation = self.state_generation
            now = loop.time()
            remaining = deadline - now
            if remaining <= 0:
                break
            if not self.monitoring and now >= run.next_attention_poll_at:
                # Reserve the next slot before awaiting so other waiters do
                # not cause extra refreshes when the monitor is unavailable.
                run.next_attention_poll_at = now + _ATTENTION_FALLBACK_POLL_S
                try:
                    if await self._bounded_poll(
                        run, min(remaining, _POLL_REFRESH_TIMEOUT_S)
                    ):
                        refresh_warning = None
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if not self._closing or (task is not None and task.cancelling()):
                        raise
                except Exception as error:  # noqa: BLE001 - wait for outcome or deadline
                    refresh_warning = f"Status refresh failed: {_describe_error(error)}"
                continue
            recheck = (
                _ATTENTION_FALLBACK_POLL_S
                if self.monitoring
                else run.next_attention_poll_at - now
            )
            # The global broadcast also publishes on shutdown and does not
            # require one waiter to clear an event that others use.
            await self.wait_for_state_change(generation, min(remaining, recheck))
        snapshot = self._snapshot(run, cursor)
        if refresh_warning is not None:
            snapshot["refresh_warning"] = refresh_warning
        if run.phase != "running":
            snapshot["wait_reason"] = "attention"
        else:
            snapshot["wait_reason"] = "service_closing" if self._closing else "deadline"
        return snapshot

    def get_output(
        self, run_id: str, *, offset: int = 0, limit: int = 50000
    ) -> dict[str, Any]:
        """Read a bounded slice of collected output with an absolute offset."""
        run = self._require_run(run_id)
        start = min(len(run.result), max(0, offset - run.output_base))
        end = start + max(1, min(limit, self.max_output_chars))
        return {
            "ok": True,
            "run_id": run_id,
            "output_text": run.result[start:end],
            "offset": run.output_base + start,
            "next_offset": run.output_base + min(end, len(run.result)),
            "total_chars": run.output_base + len(run.result),
            "earlier_output_expired": offset < run.output_base,
        }

    def get(self, run_id: str, *, cursor: int | None = None) -> dict[str, Any]:
        run = self._require_run(run_id)
        return self._snapshot(run, 0 if cursor is None else max(0, cursor))

    def _snapshot(self, run: RunState, cursor: int) -> dict[str, Any]:
        start_index = min(len(run.activity), max(0, cursor - run.activity_base))
        new_activity = run.activity[start_index : start_index + 30]
        next_cursor = run.activity_base + start_index + len(new_activity)
        result = run.result
        output_text_offset = run.output_base
        truncated = len(result) > self.max_output_chars
        if truncated:
            marker = "[earlier output truncated]\n"
            budget = self.max_output_chars - len(marker)
            tail = result[-budget:] if budget > 0 else result[-self.max_output_chars :]
            output_text_offset += len(result) - len(tail)
            result = marker + tail if budget > 0 else tail
        payload: dict[str, Any] = {
            "ok": run.phase not in {"failed", "cancel_unconfirmed"},
            "run_id": run.run_id,
            **({"title": run.title} if run.title else {}),
            "session_id": run.session_id,
            "model": run.model,
            "status": run.phase,
            "elapsed_s": round(time.time() - run.created_at, 1),
            "cursor": next_cursor,
            "activity_end": run.activity_base + len(run.activity),
            "activity": new_activity,
            "activity_more": next_cursor < run.activity_base + len(run.activity),
            "activity_gap": cursor < run.activity_base,
            "output_offset": run.output_base,
            "output_chars": run.output_base + len(run.result),
            "child_sessions": sorted(run.child_sessions),
        }
        if run.child_info:
            counts: dict[str, int] = {}
            live = run.phase in _LIVE_PHASES
            for info in run.child_info.values():
                # A stopped run is not polled again: a child last seen working
                # may since have stopped.
                status = (
                    "unknown"
                    if info["status"] == "running" and not live
                    else info["status"]
                )
                counts[status] = counts.get(status, 0) + 1
            payload["child_status"] = dict(sorted(counts.items()))
        if run.subagents != "inherit":
            payload["subagents"] = subagents_payload(run.subagents)
        if run.compactions:
            payload["compactions"] = run.compactions
        if run.fallback_models is not None:
            payload["fallback_models"] = list(run.fallback_models)
        if run.fallbacks_used:
            payload["fallbacks_used"] = run.fallbacks_used
        if flags := _run_flags(run):
            payload["flags"] = [
                {"code": code, "detail": REPLY_FLAGS[code]} for code in flags
            ]
        if run.phase not in _LIVE_PHASES:
            payload["workspace_quiescence"] = "unverified"
        if run.background_jobs_pending is not None:
            payload["background_jobs_pending"] = run.background_jobs_pending
        if run.phase in {"completed", "cancelled", "cancel_unconfirmed"}:
            payload.update(
                {
                    "output_text": result,
                    "output_text_offset": output_text_offset,
                    "truncated": truncated,
                }
            )
        if run.pending_permissions:
            payload["permissions"] = list(run.pending_permissions.values())
        if run.pending_inputs:
            payload["pending_inputs"] = [
                dict(item) for item in run.pending_inputs.values()
            ]
        if run.retry_due_at is not None:
            payload["retry"] = {
                "kind": run.retry_kind,
                "attempt": run.retry_attempts,
                "retry_at": round(run.retry_due_at, 3),
                "in_s": round(max(0.0, run.retry_due_at - time.time()), 1),
                "reason": run.retry_reason,
            }
        if run.error:
            payload["error"] = run.error
        if run.warning:
            payload["warning"] = run.warning
        if elsewhere := self._elsewhere(run):
            payload["session_note"] = elsewhere
        return payload

    async def message(
        self,
        run_id: str,
        text: str,
        delivery: Delivery,
        profile_use: ProfileUse | None = None,
    ) -> dict[str, Any]:
        run = self._require_session(run_id)
        if run.pruning:
            return {"ok": False, "run_id": run_id, "error": "run is being pruned"}
        if run.cancel_requested:
            return {"ok": False, "run_id": run_id, "error": "cancellation requested"}
        # An orchestrator's own message takes the place of any automatic
        # continuation, and starts a new series of retries.
        if run.retry_due_at is not None and not run.retry_sending:
            self._record(run, "turn.retry_replaced", {"by": "message"})
            self._reset_retry(run)
            self._notify(run)
        elif not run.retry_sending:
            self._reset_retry(run)
        return await self._message_serial(
            run_id, text, delivery, profile_use=profile_use
        )

    async def _message_serial(
        self,
        run_id: str,
        text: str,
        delivery: Delivery,
        profile_use: ProfileUse | None = None,
    ) -> dict[str, Any]:
        run = self._require_run(run_id)
        text = text.strip()
        if not text:
            return {"ok": False, "run_id": run_id, "error": "message must be non-empty"}
        if run.phase in {"interrupted", "needs_permission", "needs_input"}:
            await self._poll(run)

        async with run.control_lock:
            if run.model_switching:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": "model switch in progress; retry message after it completes",
                }
            if run.pruning:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": "run is being pruned",
                }
            if run.cancel_requested:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": "cancellation requested",
                }
            if run.pending_permissions:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": "answer pending permissions before sending a new prompt",
                }
            if run.pending_inputs:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": (
                        "the agent is waiting on a question; answer or dismiss it "
                        "with answer_agent before sending a new prompt"
                    ),
                }
            if run.phase in {"cancelled", "cancel_unconfirmed"}:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": f"run is {run.phase}",
                }
            await self._attach_profile_use(run, profile_use)
            prior_completion = (
                run.phase,
                run.awaiting_fresh_idle,
                run.fresh_post_user_seen,
                run.fresh_idle_seen,
                run.completion_admission_confirmed,
                run.latest_admission_time,
                run.admitted_user_message_id,
                run.admitted_user_message_time,
            )
            # Hold the run in "running" across the prompt/interrupt I/O gap so
            # concurrent waiters cannot observe a stale trailing idle message
            # as completion of the new turn.
            run.inflight_controls += 1
            run.controls_drained.clear()
            run.phase = "running"
            # A previously completed session may still expose its *old*
            # idle/outcome immediately after this new prompt is accepted.
            # A new user+idle pair, both newer than native admission when
            # timestamps exist, must be seen before releasing its profile.
            run.awaiting_fresh_idle = True
            run.fresh_post_user_seen = False
            run.fresh_idle_seen = False
            run.completion_dispatch_generation += 1
            dispatch_generation = run.completion_dispatch_generation
            run.completion_admission_confirmed = False
            run.latest_admission_time = None
            run.admitted_user_message_id = None
            run.admitted_user_message_time = None
            run.child_refresh_at = 0.0
            run.child_permission_refresh_at = 0.0
            self._notify(run)

        # Native v2 session events and admitted inputs use epoch milliseconds.
        # A local boundary also protects ambiguous HTTP failures where no
        # admitted response reaches us.
        attempt_boundary = float(math.ceil(time.time() * 1000))
        try:
            if delivery == "steer":
                admitted = await self._post_prompt(run.session_id, text, "steer")
            elif delivery == "interrupt":
                await self._interrupt_session(run.session_id)
                for child_id in list(run.all_sessions - {run.session_id}):
                    with contextlib.suppress(httpx.HTTPError):
                        await self._interrupt_session(child_id)
                admitted = await self._post_prompt(run.session_id, text, "queue")
            else:
                admitted = await self._post_prompt(run.session_id, text, "queue")
            async with run.control_lock:
                created = admitted.get("timeCreated")
                boundary = (
                    float(created)
                    if isinstance(created, (int, float))
                    and not isinstance(created, bool)
                    else attempt_boundary
                )
                run.latest_admission_time = max(
                    run.latest_admission_time or 0.0, boundary
                )
                if admitted.get("type") == "user" and isinstance(
                    admitted.get("id"), str
                ):
                    run.admitted_user_message_id = str(admitted["id"])
                if dispatch_generation == run.completion_dispatch_generation:
                    run.completion_admission_confirmed = True
                self._record(run, f"message.{delivery}", {"text": text[:500]})
                self._notify(run)
        except Exception as exc:
            async with run.control_lock:
                if dispatch_generation != run.completion_dispatch_generation:
                    raise
                if _prompt_never_admitted(exc):
                    # Not sent, or refused: restore the prior turn's completion
                    # fence and allow a previously completed profile to release
                    # when the dispatch ticket drains. A cancellation may have
                    # moved on meanwhile; its phase stays.
                    prior_phase = prior_completion[0]
                    if run.phase == "running" and not run.cancel_requested:
                        run.phase = prior_phase
                    (
                        _,
                        run.awaiting_fresh_idle,
                        run.fresh_post_user_seen,
                        run.fresh_idle_seen,
                        run.completion_admission_confirmed,
                        run.latest_admission_time,
                        run.admitted_user_message_id,
                        run.admitted_user_message_time,
                    ) = prior_completion
                    run.warning = f"prompt was not dispatched: {_describe_error(exc)}"
                    event = "prompt.not_dispatched"
                else:
                    # HTTP 5xx / timeout after connection can be ambiguous: the
                    # backend may have accepted the prompt before its response
                    # was lost. Keep the lease, but permit new user+idle events
                    # *after* this attempt to establish eventual native
                    # completion.
                    run.completion_admission_confirmed = True
                    run.latest_admission_time = max(
                        run.latest_admission_time or 0.0, attempt_boundary
                    )
                    run.warning = (
                        f"prompt submission uncertain: {type(exc).__name__}; "
                        "verify native session before clearing its profile"
                    )
                    event = "prompt.submission_uncertain"
                self._record(
                    run,
                    event,
                    {"error_type": type(exc).__name__, "delivery": delivery},
                )
                self._notify(run)
            raise
        finally:
            # The ticket fences backend dispatch only. An informational poll
            # must not delay an independent cancellation of the submitted turn.
            await self._finish_control(run)

        await self._poll(run)
        return {
            "ok": True,
            "run_id": run_id,
            "delivery": delivery,
            "status": run.phase,
        }

    async def reply_permission(
        self,
        run_id: str,
        permission_id: str,
        response: Literal["once", "always", "reject"],
        profile_use: ProfileUse | None = None,
    ) -> dict[str, Any]:
        run = self._require_session(run_id)
        if run.cancel_requested:
            return {"ok": False, "run_id": run_id, "error": "cancellation requested"}
        return await self._reply_permission_serial(
            run_id, permission_id, response, profile_use=profile_use
        )

    def _open_resume_fence(self, run: RunState) -> tuple[_ResumeFence, int]:
        """Fence a dispatch that resumes the admitted turn; the lock is held.

        A permission reply or a settled form resumes the turn without a new
        user message, so completion needs a fresh idle after this attempt
        rather than trusting the preceding outcome. Returns the earlier fence,
        for a dispatch that provably changed nothing, and this attempt's
        generation.
        """
        prior: _ResumeFence = (
            run.awaiting_fresh_idle,
            run.fresh_post_user_seen,
            run.fresh_idle_seen,
            run.completion_admission_confirmed,
            run.latest_admission_time,
            run.admitted_user_message_id,
            run.admitted_user_message_time,
        )
        run.awaiting_fresh_idle = True
        run.fresh_post_user_seen = True
        run.fresh_idle_seen = False
        run.completion_dispatch_generation += 1
        run.completion_admission_confirmed = False
        run.latest_admission_time = float(math.ceil(time.time() * 1000))
        run.admitted_user_message_id = None
        run.admitted_user_message_time = None
        run.inflight_controls += 1
        run.controls_drained.clear()
        return prior, run.completion_dispatch_generation

    @staticmethod
    def _restore_resume_fence(run: RunState, prior: _ResumeFence) -> None:
        """Put back a fence whose dispatch never reached or never moved OpenCode.

        Only the completion fence is restored, never the phase: a poll or a
        cancellation may have moved the phase on meanwhile.
        """
        (
            run.awaiting_fresh_idle,
            run.fresh_post_user_seen,
            run.fresh_idle_seen,
            run.completion_admission_confirmed,
            run.latest_admission_time,
            run.admitted_user_message_id,
            run.admitted_user_message_time,
        ) = prior

    async def _reply_permission_serial(
        self,
        run_id: str,
        permission_id: str,
        response: Literal["once", "always", "reject"],
        profile_use: ProfileUse | None = None,
    ) -> dict[str, Any]:
        run = self._require_run(run_id)
        await self._poll(run)
        async with run.control_lock:
            refusal = self._permission_refusal(run, permission_id)
            if refusal is not None:
                return refusal
            if permission_id in run.replying:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": "permission request is already being answered",
                }
            run.replying.add(permission_id)
        try:
            # One resuming dispatch per run at a time, so that no attempt's
            # fence snapshot captures another attempt still in flight.
            async with run.reply_lock:
                result = await self._send_permission_reply(
                    run, permission_id, response, profile_use
                )
        finally:
            run.replying.discard(permission_id)
        if result["ok"]:
            await self._poll(run)
        return result

    @staticmethod
    def _permission_refusal(run: RunState, permission_id: str) -> dict[str, Any] | None:
        if run.pruning:
            return {"ok": False, "run_id": run.run_id, "error": "run is being pruned"}
        if run.cancel_requested:
            return {
                "ok": False,
                "run_id": run.run_id,
                "error": "cancellation requested",
            }
        if permission_id not in run.pending_permissions:
            return {
                "ok": False,
                "run_id": run.run_id,
                "error": "permission request not found",
            }
        return None

    async def _send_permission_reply(
        self,
        run: RunState,
        permission_id: str,
        response: Literal["once", "always", "reject"],
        profile_use: ProfileUse | None,
    ) -> dict[str, Any]:
        """Dispatch one permission reply; the caller holds ``reply_lock``."""
        async with run.control_lock:
            refusal = self._permission_refusal(run, permission_id)
            if refusal is not None:
                return refusal
            owner = run.pending_permissions[permission_id].get("sessionID")
            session_id = owner if isinstance(owner, str) and owner else run.session_id
            await self._attach_profile_use(run, profile_use)
            prior, reply_generation = self._open_resume_fence(run)
            self._notify(run)

        try:
            await self._request(
                "POST",
                f"/api/session/{session_id}/permission/{permission_id}/reply",
                body={"decision": response},
            )
            async with run.control_lock:
                if reply_generation == run.completion_dispatch_generation:
                    run.completion_admission_confirmed = True
                run.pending_permissions.pop(permission_id, None)
                run.child_permission_refresh_at = 0.0
                self._record(
                    run,
                    "permission.replied",
                    {"id": permission_id, "response": response},
                )
                self._notify(run)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # No request reached OpenCode. Restore the earlier permission
            # state and completion fence, retaining any already-live lease.
            async with run.control_lock:
                if reply_generation == run.completion_dispatch_generation:
                    self._restore_resume_fence(run, prior)
                    run.warning = (
                        f"permission reply not dispatched: {type(exc).__name__}"
                    )
                    self._record(
                        run,
                        "permission.reply_not_dispatched",
                        {"id": permission_id, "error_type": type(exc).__name__},
                    )
                    self._notify(run)
            raise
        except (Exception, asyncio.CancelledError) as exc:
            # A timeout, server error or caller cancellation can occur after
            # native acceptance. Keep the lease, but permit later native
            # idle evidence newer than the reply-attempt timestamp to
            # demonstrate that the resumed turn actually terminated.
            async with run.control_lock:
                if reply_generation == run.completion_dispatch_generation:
                    run.completion_admission_confirmed = True
                    run.warning = (
                        f"permission reply uncertain: {type(exc).__name__}; "
                        "verify native session before clearing its profile"
                    )
                    self._record(
                        run,
                        "permission.reply_uncertain",
                        {"id": permission_id, "error_type": type(exc).__name__},
                    )
                    self._notify(run)
            raise
        finally:
            await self._finish_control(run)
        return {
            "ok": True,
            "run_id": run.run_id,
            "permission_id": permission_id,
            "response": response,
        }

    async def answer_input(
        self,
        run_id: str,
        input_id: str,
        *,
        answers: dict[str, Any] | None = None,
        dismiss_message: str | None = None,
        profile_use: ProfileUse | None = None,
    ) -> dict[str, Any]:
        """Answer a pending OpenCode form, or dismiss it with a message.

        Exactly one of ``answers`` (values by field key) or ``dismiss_message``
        is given. Either resumes the agent's waiting turn, so the completion
        fence matches a permission reply.
        """
        if (answers is None) == (dismiss_message is None):
            message = "give either answers or a dismissal message"
            raise ValueError(message)
        run = self._require_session(run_id)
        if run.cancel_requested:
            return {"ok": False, "run_id": run_id, "error": "cancellation requested"}
        await self._poll(run)
        async with run.control_lock:
            refusal = self._input_refusal(run, input_id)
            if refusal is not None:
                return refusal
            if input_id in run.answering:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "input_id": input_id,
                    "error": "input request is already being answered",
                }
            if answers is not None:
                problem = _answer_problem(run.pending_inputs[input_id], answers)
                if problem is not None:
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "input_id": input_id,
                        "error": problem,
                    }
            run.answering.add(input_id)
        try:
            # Shared with permission replies: one resuming dispatch at a time.
            async with run.reply_lock:
                result = await self._send_input_settlement(
                    run,
                    input_id,
                    answers=answers,
                    dismiss_message=dismiss_message,
                    profile_use=profile_use,
                )
        finally:
            run.answering.discard(input_id)
            if (
                input_id not in run.pending_inputs
                and input_id not in run.settled_inputs
            ):
                # A poll saw the form go while this attempt was in flight and
                # left the outcome to it, but the attempt did not settle it.
                self._record(
                    run,
                    "input.resolved",
                    {"id": input_id, "outcome": "no_longer_pending"},
                )
        await self._poll(run)
        return {**result, "status": run.phase}

    @staticmethod
    def _input_refusal(run: RunState, input_id: str) -> dict[str, Any] | None:
        if run.pruning:
            return {"ok": False, "run_id": run.run_id, "error": "run is being pruned"}
        if run.cancel_requested:
            return {
                "ok": False,
                "run_id": run.run_id,
                "error": "cancellation requested",
            }
        if input_id not in run.pending_inputs:
            return {
                "ok": False,
                "run_id": run.run_id,
                "input_id": input_id,
                "error": "input request not found; it may already be settled",
            }
        return None

    async def _send_input_settlement(
        self,
        run: RunState,
        input_id: str,
        *,
        answers: dict[str, Any] | None,
        dismiss_message: str | None,
        profile_use: ProfileUse | None,
    ) -> dict[str, Any]:
        """Dispatch one answer or dismissal; the caller holds ``reply_lock``."""
        action = "answered" if answers is not None else "dismissed"
        noun = "answer" if answers is not None else "dismissal"
        async with run.control_lock:
            refusal = self._input_refusal(run, input_id)
            if refusal is not None:
                return refusal
            owner = run.pending_inputs[input_id].get("session_id")
            session_id = owner if isinstance(owner, str) and owner else run.session_id
            await self._attach_profile_use(run, profile_use)
            prior, answer_generation = self._open_resume_fence(run)
            self._notify(run)

        path = f"/api/session/{session_id}/form/{input_id}"
        try:
            try:
                if answers is not None:
                    await self._request(
                        "POST", f"{path}/reply", body={"answer": answers}
                    )
                else:
                    await self._request(
                        "DELETE", path, params={"message": dismiss_message or ""}
                    )
            except httpx.HTTPStatusError as exc:
                if not exc.response.is_client_error:
                    raise
                return await self._refused_settlement(
                    run, input_id, exc.response, noun, prior, answer_generation
                )
            async with run.control_lock:
                if answer_generation == run.completion_dispatch_generation:
                    run.completion_admission_confirmed = True
                self._settle_input(run, input_id, action)
                self._notify(run)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # No request reached OpenCode: the form is still pending there.
            async with run.control_lock:
                if answer_generation == run.completion_dispatch_generation:
                    self._restore_resume_fence(run, prior)
                    run.warning = f"input answer not dispatched: {type(exc).__name__}"
                    self._record(
                        run,
                        "input.answer_not_dispatched",
                        {"id": input_id, "error_type": type(exc).__name__},
                    )
                    self._notify(run)
            raise
        except (Exception, asyncio.CancelledError) as exc:
            # A timeout, server error or caller cancellation can follow
            # OpenCode's acceptance. Keep the lease; later idle evidence newer
            # than this attempt shows whether the resumed turn ended.
            async with run.control_lock:
                if answer_generation == run.completion_dispatch_generation:
                    run.completion_admission_confirmed = True
                    run.warning = (
                        f"input answer uncertain: {type(exc).__name__}; "
                        "verify native session before clearing its profile"
                    )
                    self._record(
                        run,
                        "input.answer_uncertain",
                        {"id": input_id, "error_type": type(exc).__name__},
                    )
                    self._notify(run)
            raise
        finally:
            await self._finish_control(run)
        return {
            "ok": True,
            "run_id": run.run_id,
            "input_id": input_id,
            "action": action,
        }

    async def _refused_settlement(  # noqa: PLR0913, PLR0917 - one attempt's state
        self,
        run: RunState,
        input_id: str,
        response: httpx.Response,
        noun: str,
        prior: _ResumeFence,
        answer_generation: int,
    ) -> dict[str, Any]:
        """OpenCode refused, so nothing it holds changed and no turn resumed."""
        status = response.status_code
        tag, detail = _opencode_error(response)
        settled = tag == "FormAlreadySettledError" or (
            status == _HTTP_CONFLICT and tag is None
        )
        gone = tag == "FormNotFoundError" or (
            status == _HTTP_NOT_FOUND and tag != "SessionNotFoundError"
        )
        async with run.control_lock:
            if answer_generation == run.completion_dispatch_generation:
                self._restore_resume_fence(run, prior)
            if settled:
                self._settle_input(run, input_id, "already_settled")
                error = (
                    "input request was already answered or dismissed elsewhere; "
                    "nothing was sent"
                )
            elif gone:
                self._settle_input(run, input_id, "not_found")
                error = "input request no longer exists in OpenCode"
            else:
                reason = detail or f"HTTP {status}"
                error = f"OpenCode refused the {noun}: {reason}"
            self._notify(run)
        return {
            "ok": False,
            "run_id": run.run_id,
            "input_id": input_id,
            "error": error,
            **({"settled": True} if settled or gone else {}),
        }

    async def _finish_control(self, run: RunState) -> None:
        """Release backend dispatch, then recheck any earlier uncertain stop."""
        async with run.control_lock:
            run.inflight_controls = max(0, run.inflight_controls - 1)
            if run.inflight_controls == 0:
                run.controls_drained.set()
            self._notify(run)
            should_retry = (
                run.cancel_requested
                and run.phase == "cancel_unconfirmed"
                and not run.busy
            )
        if should_retry and (run.reconcile_task is None or run.reconcile_task.done()):
            task = asyncio.create_task(self.cancel(run.run_id))
            run.reconcile_task = task
            task.add_done_callback(
                lambda finished: self._reconcile_task_finished(run, finished)
            )

    @staticmethod
    def _reconcile_task_finished(
        run: RunState, task: asyncio.Task[dict[str, Any]]
    ) -> None:
        """Consume a detached cancellation retry's result or exception."""
        if run.reconcile_task is task:
            run.reconcile_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logging.getLogger(__name__).warning(
                "Post-drain cancellation retry for %s failed: %s",
                run.run_id,
                type(error).__name__,
            )

    async def cancel(self, run_id: str) -> dict[str, Any]:
        """Fence new commands before interrupting root and child sessions."""
        run = self._require_session(run_id)
        async with run.cancel_lock:
            async with run.control_lock:
                if run.pruning:
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "error": "run is being pruned",
                    }
                previous_intent = run.cancel_requested
                # Once set, no new MCP command may register a backend dispatch.
                run.cancel_requested = True
                stall_task = run.stall_task
                if stall_task is not None and not stall_task.done():
                    stall_task.cancel()
                if run.retry_due_at is not None:
                    self._record(run, "turn.retry_cancelled", {})
                    self._reset_retry(run)
                terminal = (
                    run.phase in {"completed", "failed", "cancelled"} and not run.busy
                )
            try:
                if terminal:
                    run.child_refresh_at = 0.0
                    if (
                        await self._refresh_children(run)
                        and await self._owned_background_jobs(run) == ()
                    ):
                        async with run.control_lock:
                            run.cancel_requested = previous_intent
                            return {
                                "ok": True,
                                "run_id": run_id,
                                "status": run.phase,
                                **({"error": run.error} if run.error else {}),
                            }
                controls_pending = False
                try:
                    async with asyncio.timeout(_CONTROL_DRAIN_TIMEOUT_S):
                        if run.inflight_controls:
                            await run.controls_drained.wait()
                except TimeoutError:
                    controls_pending = True
                # Even on a timed-out dispatch, make a best-effort backend
                # interrupt, but never report confirmed cancellation.
                return await self._cancel_serial(
                    run_id, controls_pending=controls_pending
                )
            except asyncio.CancelledError as exc:
                self._mark_cancel_aborted(run, exc)
                raise
            except Exception as exc:  # noqa: BLE001 - keep run recoverable
                self._mark_cancel_aborted(run, exc)
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": "cancel_unconfirmed",
                    "error": run.error,
                }

    def _mark_cancel_aborted(self, run: RunState, exc: BaseException) -> None:
        """Persist a recoverable state when cancellation itself is aborted."""
        run.phase = "cancel_unconfirmed"
        run.error = f"cancellation aborted: {type(exc).__name__}: {exc}"
        try:
            self._notify(run)
        except Exception:
            logging.getLogger(__name__).exception(
                "Unable to persist interrupted cancellation %s", run.run_id
            )

    async def _stop_owned_background_jobs(self, run: RunState) -> None:
        """Use only OpenCode handles returned for this root's current lineage."""
        try:
            async with asyncio.timeout(_BACKGROUND_JOB_IO_TIMEOUT_S):
                jobs = await self._background_jobs(
                    run.all_sessions, root=run.session_id
                )
                for job in jobs or ():
                    if job.status == "running" and _JOB_HANDLE.fullmatch(job.id):
                        await self._stop_background_job(job)
        except TimeoutError:
            # The verification pass decides whether anything is still pending.
            return

    async def _stop_background_job(self, job: _BackgroundJob) -> None:
        try:
            await self._request("POST", f"{_BACKGROUND_JOB_PATH}/{job.id}/cancel")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {_HTTP_NOT_FOUND, _HTTP_METHOD_NOT_ALLOWED}:
                await self._stop_legacy_shell_job(job)
        except httpx.HTTPError:
            pass  # A lost response is not evidence that the job is still running.

    async def _stop_legacy_shell_job(self, job: _BackgroundJob) -> None:
        """On OpenCode 2.3.2, stop a verified shell by its native handle."""
        if (
            job.shell_id is None
            or not job.shell_id.startswith("sh_")
            or not _JOB_HANDLE.fullmatch(job.shell_id)
        ):
            return
        path = f"/api/shell/{job.shell_id}"
        try:
            reply = await self._request("GET", f"/api/session/{job.session_id}")
            session = _as_dict(_as_dict(reply.json()).get("data"))
            directory = _session_directory(session)
            if session.get("id") != job.session_id or not directory:
                return
            params = {"location[directory]": directory}
            reply = await self._request("GET", path, params=params)
            shell = _as_dict(_as_dict(reply.json()).get("data"))
            if (
                shell.get("id") == job.shell_id
                and shell.get("status") == "running"
                and _as_dict(shell.get("metadata")).get("sessionID") == job.session_id
            ):
                await self._request("DELETE", path, params=params)
        except (httpx.HTTPError, ValueError):
            pass  # The subsequent outbox read verifies the actual state.

    async def _cancel_serial(
        self, run_id: str, *, controls_pending: bool = False
    ) -> dict[str, Any]:
        """Stop root and descendants, reporting incomplete or unverified shutdown."""
        run = self._require_run(run_id)
        errors: dict[str, str] = {}
        interrupted: set[str] = set()
        still_active: list[str] = []
        idle_confirmed: set[str] = set()
        jobs: tuple[_BackgroundJob, ...] | None = None

        for attempt in range(_CANCEL_CONFIRM_RETRIES):
            # Errors describe the current observation, not all previous retries.
            # A stale inbox failure must not poison a later successful check.
            errors = (
                {"controls": "backend dispatch still in flight"}
                if controls_pending or run.inflight_controls
                else {}
            )
            idle_confirmed.clear()
            idle_candidates: set[str] = set()
            inbox_clear: set[str] = set()
            run.child_refresh_at = 0.0
            if not await self._refresh_children(run):
                errors["discovery"] = "child-session discovery incomplete"
            else:
                errors.pop("discovery", None)
                await self._stop_owned_background_jobs(run)

            for session_id in [*sorted(run.child_sessions), run.session_id]:
                if is_codex_session(session_id):
                    # A waiting prompt would begin as the turn before it ends.
                    self._codex.hold(session_id)
                if session_id not in interrupted:
                    try:
                        confirmed_interrupt = await self._interrupt_session(session_id)
                    except httpx.HTTPError as exc:
                        errors[session_id] = str(exc)[:250]
                    else:
                        if confirmed_interrupt:
                            interrupted.add(session_id)
                            errors.pop(session_id, None)
                        else:
                            # False is OpenCode's idle signal, not a confirmed stop.
                            idle_candidates.add(session_id)
                            errors.pop(session_id, None)

                try:
                    response = await self._request(
                        "GET", f"/api/session/{session_id}/inbox"
                    )
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == _HTTP_NOT_FOUND:
                        inbox_clear.add(session_id)
                        continue
                    errors[f"inbox:{session_id}"] = str(exc)[:250]
                    continue
                except httpx.HTTPError as exc:
                    errors[f"inbox:{session_id}"] = str(exc)[:250]
                    continue
                try:
                    inbox_data = _as_dict(response.json()).get("data")
                except ValueError as exc:
                    errors[f"inbox:{session_id}"] = str(exc)[:250]
                    continue
                if not isinstance(inbox_data, list):
                    errors[f"inbox:{session_id}"] = "malformed inbox response"
                    continue
                inbox_items = _as_list(inbox_data)
                errors.pop(f"inbox:{session_id}", None)
                if not inbox_items:
                    inbox_clear.add(session_id)

                for raw_item in inbox_items:
                    inbox_id = _as_dict(raw_item).get("id")
                    if not isinstance(inbox_id, str):
                        errors[f"inbox:{session_id}"] = "malformed inbox item"
                        continue
                    try:
                        await self._request(
                            "DELETE",
                            f"/api/session/{session_id}/inbox/{inbox_id}",
                        )
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != _HTTP_NOT_FOUND:
                            errors[f"delete:{session_id}:{inbox_id}"] = str(exc)[:250]
                        else:
                            errors.pop(f"delete:{session_id}:{inbox_id}", None)
                    except httpx.HTTPError as exc:
                        errors[f"delete:{session_id}:{inbox_id}"] = str(exc)[:250]
                    else:
                        errors.pop(f"delete:{session_id}:{inbox_id}", None)
                        errors[f"inbox:{session_id}"] = (
                            "inbox cleanup needs verification"
                        )

            run.child_refresh_at = 0.0
            if not await self._refresh_children(run):
                errors["discovery"] = "child-session discovery incomplete"
            else:
                errors.pop("discovery", None)

            jobs = await self._owned_background_jobs(run)
            if jobs is None:
                errors["background_jobs"] = "OpenCode background job status unavailable"
            elif jobs:
                errors["background_jobs"] = (
                    f"{len(jobs)} OpenCode background job(s) or notices pending"
                )
            try:
                response = await self._read_active(run.session_id)
                data = _as_dict(response.json()).get("data")
                if not isinstance(data, dict):
                    message = "malformed active-session response"
                    raise ValueError(message)  # noqa: TRY301
                active_ids = set(cast("dict[str, Any]", data))
                still_active = sorted(active_ids.intersection(run.all_sessions))
                interrupted.difference_update(still_active)
                errors.pop("active_check", None)
                # A false interrupt is only an idle *observation*. An empty
                # foreground list cannot prove that queued/background work
                # stopped. Require a terminal session outcome (or confirmed
                # absence) before accepting a non-acknowledged interruption.
                for session_id in idle_candidates & inbox_clear - active_ids:
                    try:
                        session_response = await self._request(
                            "GET", f"/api/session/{session_id}"
                        )
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code == _HTTP_NOT_FOUND:
                            idle_confirmed.add(session_id)
                        else:
                            errors[session_id] = str(exc)[:250]
                        continue
                    except httpx.HTTPError as exc:
                        errors[session_id] = str(exc)[:250]
                        continue
                    session_outcome = _as_dict(
                        _as_dict(session_response.json()).get("data")
                    ).get("outcome")
                    # A completed or failed session is already terminated:
                    # there is nothing left to interrupt once the active map
                    # and inbox both confirm it is idle.
                    if session_outcome in {
                        "succeeded",
                        "failed",
                        "interrupted",
                        "cancelled",
                    }:
                        idle_confirmed.add(session_id)
                for session_id in run.all_sessions - interrupted - idle_confirmed:
                    errors[session_id] = "backend interruption not confirmed"
                for session_id in idle_confirmed:
                    errors.pop(session_id, None)
            except (httpx.HTTPError, ValueError) as exc:
                errors["active_check"] = str(exc)[:250]

            if (
                not errors
                and not still_active
                and run.all_sessions.issubset(interrupted | idle_confirmed)
            ):
                break
            if attempt < _CANCEL_CONFIRM_RETRIES - 1:
                await asyncio.sleep(0.2)

        complete = (
            not errors
            and not still_active
            and run.all_sessions.issubset(interrupted | idle_confirmed)
        )
        async with run.control_lock:
            run.phase = "cancelled" if complete else "cancel_unconfirmed"
            run.background_jobs_pending = len(jobs) if jobs is not None else None
            run.error = (
                None
                if complete
                else f"cancellation unconfirmed: {errors}; active: {still_active}"
            )
            if complete:
                run.warning = None
                run.pending_permissions.clear()
                run.pending_inputs.clear()
                run.inflight_controls = 0
                run.controls_drained.set()
            self._record(
                run,
                "run.cancelled" if complete else "run.cancel.unconfirmed",
                {"sessions": len(run.all_sessions)},
            )
            self._notify(run)
        return {
            "ok": complete,
            "run_id": run_id,
            "status": "cancelled" if complete else "cancel_unconfirmed",
            "errors": errors,
            "still_active": still_active,
            "interrupt_evidence": {
                session_id: ("ack" if session_id in interrupted else "idle")
                for session_id in interrupted | idle_confirmed
            },
        }

    def profile_for_run(self, run_id: str) -> tuple[str, bool]:
        """Return the original agent and whether MCP profile ownership was known."""
        run = self._require_run(run_id)
        return run.agent, run.managed_profile

    async def _attach_profile_use(
        self, run: RunState, candidate: ProfileUse | None
    ) -> None:
        """Bind a new reservation outside the event loop before dispatch."""
        if candidate is None or run.profile_use is not None:
            return
        await asyncio.to_thread(
            candidate.bind,
            run.run_id,
            run.session_id,
            self._store.path if self._store is not None else None,
        )
        run.profile_use = candidate
        run.managed_profile = True

    def has_active_profile(self, name: str) -> bool:
        """Prevent removing an agent profile used by a running MCP job."""
        return any(
            run.agent == name and (run.phase in _OCCUPYING_PHASES or run.busy)
            for run in self._runs.values()
        )

    async def _model_records(self) -> list[dict[str, Any]]:
        """Read OpenCode's models for connected providers, refreshing the cache.

        The native records include provider settings and headers (which can
        carry credentials); callers must only copy whitelisted fields. While
        OpenCode is still loading providers, re-read for up to
        ``catalogue_settle_s``; a catalogue that is still missing a curated
        provider is returned and reused only briefly.
        """
        async with self._catalogue_lock:
            return await self._settle_model_records()

    async def _settle_model_records(
        self, wanted: str | None = None
    ) -> list[dict[str, Any]]:
        """Re-read until curated providers load; wait at most once per gap.

        While OpenCode may still be loading, also wait for the ``wanted`` model,
        unless models have come in and no more are added.
        """
        # A gap that already outlasted the deadline is likely a disconnected
        # provider: read once instead of waiting again until the brief TTL ends.
        recent_gap = (
            bool(self.catalogue_missing_providers)
            and time.monotonic() < self._catalogue_expires_at
        )
        settle_s = 0.0 if recent_gap else self.catalogue_settle_s
        deadline = time.monotonic() + settle_s
        expected = {model.partition("/")[0] for model in self.model_policy.allowed} - {
            CODEX_PROVIDER
        }
        known: set[str] = set()
        grew_at = 0.0
        while True:
            records, catalogue = _model_records(await self._read_list(_MODELS_PATH))
            now = time.monotonic()
            if known != set(catalogue):
                known, grew_at = set(catalogue), now
            loaded = {model.partition("/")[0] for model in catalogue}
            missing = tuple(sorted(expected - loaded))
            late = (
                wanted is not None
                and wanted not in catalogue
                and self._may_be_loading(_MODELS_PATH)
                and not (known and now - grew_at >= _CATALOGUE_STEADY_S)
            )
            if not late and (not missing or now >= deadline):
                break
            await asyncio.sleep(_CATALOGUE_SETTLE_POLL_S)
        # Only now: a slow Codex would use up the time meant for OpenCode.
        if self.codex_enabled:
            try:
                more, offered = _model_records(await self._codex.models())
            except (httpx.HTTPError, CodexError) as exc:
                logging.getLogger(__name__).warning(
                    "Codex's models are unavailable: %s", exc
                )
            else:
                records += more
                catalogue |= offered
                loaded |= {model.partition("/")[0] for model in offered}
        self._catalogue = catalogue
        # A provider still loading keeps what was known about it.
        self._free_models = _free_models(records) | {
            model
            for model in self._free_models
            if model.partition("/")[0] not in loaded
        }
        self._catalogue_expires_at = time.monotonic() + (
            _CATALOGUE_INCOMPLETE_TTL_S
            if missing or (self.codex_enabled and CODEX_PROVIDER not in loaded)
            else self.catalogue_ttl_s
        )
        self.catalogue_missing_providers = missing
        return records

    async def model_catalogue(self) -> dict[str, frozenset[str]]:
        """Enabled provider/model IDs and their variants, cached briefly."""
        if self._catalogue is None or time.monotonic() >= self._catalogue_expires_at:
            await self._model_records()
        assert self._catalogue is not None
        return self._catalogue

    async def free_models(self) -> frozenset[str]:
        """Models known to cost nothing; none when prices cannot be read."""
        await self.model_catalogue()
        return self._free_models

    async def codex_quota(self) -> tuple[QuotaWindow, ...]:
        """What is left of the Codex allowance; raises like ``go_quota``."""
        if not self.codex_enabled:
            message = "Codex is off"
            raise QuotaUnavailableError(message)
        try:
            return read_codex_quota(await self._codex.rate_limits())
        except (httpx.HTTPError, CodexError) as exc:
            message = f"Codex could not be asked: {exc}"
            raise QuotaUnavailableError(message) from exc

    async def go_quota(self) -> tuple[QuotaWindow, ...]:
        """What is left of the OpenCode Go quota, cached briefly.

        Raises ``QuotaUnavailableError`` when OpenCode cannot tell.
        """
        async with self._go_quota_lock:
            if self._go_quota is not None and time.monotonic() < self._go_quota[1]:
                return self._go_quota[0]
            self._go_quota = None
            try:
                reply = await self._request(
                    "GET", _USAGE_LIMITS_PATH, timeout=_USAGE_LIMITS_TIMEOUT_S
                )
                quota = read_go_quota(reply.json())
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                message = (
                    "this OpenCode version does not report usage limits"
                    if status == _HTTP_NOT_FOUND
                    else f"OpenCode could not read the usage limits (HTTP {status})"
                )
                raise QuotaUnavailableError(message) from exc
            except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
                message = f"OpenCode could not be asked: {type(exc).__name__}"
                raise QuotaUnavailableError(message) from exc
            self._go_quota = (quota, time.monotonic() + _GO_QUOTA_TTL_S)
            return quota

    async def select_model(
        self, requested: str | None, agent_model: str | None = None
    ) -> str:
        """Resolve and permit a model, consulting OpenCode only when needed."""
        candidate = self.model_policy.candidate(requested, agent_model)
        catalogue = None
        if self.model_policy.needs_catalogue(candidate):
            try:
                catalogue = await self.catalogue_with(candidate)
            except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "model catalogue unavailable: %s", exc
                )
        return self.model_policy.select(candidate, catalogue=catalogue)

    async def _read_list(self, path: str) -> list[Any]:
        """Read one of the lists that OpenCode loads when first asked."""
        response = await self._request("GET", path)
        if self._loading_until.get(path) == math.inf:
            self._loading_until[path] = time.monotonic() + _LIST_SETTLE_S[path]
        return _as_list(_as_dict(response.json()).get("data"))

    def _may_be_loading(self, path: str) -> bool:
        """Whether OpenCode's list at ``path`` may still be incomplete."""
        return time.monotonic() < self._loading_until.get(path, 0.0)

    async def catalogue_with(self, model: str) -> dict[str, frozenset[str]]:
        """OpenCode's models; while it loads them, wait for ``model`` to appear."""
        base = model.partition("#")[0]
        if not is_codex_model(base) and self._may_be_loading(_MODELS_PATH):
            async with self._catalogue_lock:
                if self._catalogue is None or base not in self._catalogue:
                    await self._settle_model_records(base)
        return await self.model_catalogue()

    async def set_default_model(self, value: object) -> dict[str, Any]:
        """Make ``value`` the model of new runs that name none."""
        if not isinstance(value, str) or not value.strip():
            return {"ok": False, "error": "model must be a non-empty string"}
        try:
            model = await self.select_model(value.strip())
            # On the event loop, like configure_models: two changes at once
            # could otherwise leave another policy in memory than on disk.
            policy = self.model_policy.configure(
                add_models=[model],
                default_model=model,
                # Said outright, or the old default would become a fallback.
                fallback_models=[
                    item for item in self.model_policy.fallbacks if item != model
                ],
            )
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        self._publish_state_change()
        return {"ok": True, "default_model": policy["default_model"]}

    async def offered_models(self) -> list[dict[str, Any]]:
        """Models a run may use now, with what helps to choose one."""
        entries = await self.available_models(detail=True)
        free = self._free_models
        return [
            {
                **{
                    key: item.get(key)
                    for key in ("model", "name", "variants", "context_tokens")
                },
                "cost_per_mtok": item.get("cost_per_mtok"),
                "free": item["model"] in free,
            }
            for item in entries
            if item["enabled"] and item["allowed"] and item.get("tools") is not False
        ]

    async def available_models(self, *, detail: bool = False) -> list[dict[str, Any]]:
        """Describe connected providers' models without connection details."""
        records = await self._model_records()
        catalogue = self._catalogue
        visible: list[dict[str, Any]] = []
        for info in records:
            candidate = str(info["_model"])
            entry: dict[str, Any] = {
                "model": candidate,
                "enabled": info.get("enabled") is not False,
                "status": info.get("status"),
                "allowed": self.model_policy.permits(candidate, catalogue),
                "allowlisted": candidate in self.model_policy.allowed,
            }
            if detail:
                entry.update(_model_details(info))
            visible.append(entry)
        return sorted(visible, key=lambda item: str(item["model"]))

    async def find_models(
        self, query: str, *, provider: str = "", limit: int = 10
    ) -> dict[str, Any]:
        """Rank connected-provider models by every word in ``query``."""
        entries = await self.available_models(detail=True)
        wanted_provider = provider.strip().casefold()
        if wanted_provider:
            entries = [
                item
                for item in entries
                if str(item["model"]).partition("/")[0].casefold() == wanted_provider
            ]
        tokens = _search_text(query).split()
        ranked = [
            (score, item)
            for item in entries
            if (score := _rank_model(item, tokens)) is not None
        ]
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        result: dict[str, Any] = {
            "match_count": len(ranked),
            "models": [item for _, item in ranked[: max(1, limit)]],
        }
        if not ranked and tokens:
            result["did_you_mean"] = _similar_models(entries, tokens)
        if self.catalogue_missing_providers:
            result["catalogue_incomplete"] = self.catalogue_gap()
        return result

    def catalogue_gap(self) -> dict[str, Any]:
        """Explain that an empty or short result may only mean OpenCode is loading."""
        return {
            "missing_providers": list(self.catalogue_missing_providers),
            "note": (
                "OpenCode had not reported these curated providers' models; "
                "it may still be loading them or they may be disconnected. "
                "Retry shortly before concluding a model does not exist."
            ),
        }

    async def switch_run_model(self, run_id: str, model: str) -> dict[str, Any]:
        """Set the model for future turns; do not restart running inference."""
        selected = await self.select_model(model)
        run = self._require_session(run_id)
        if is_codex_model(selected) != is_codex_session(run.session_id):
            message = (
                "a run cannot move between OpenCode and Codex; start a new one with "
                "that model"
            )
            raise ValueError(message)
        async with run.control_lock:
            # Re-check a concurrent policy change without network I/O under
            # the lock, using the cached catalogue (at most TTL-old, or older
            # if the model was allowlisted and select_model skipped a fetch).
            self.model_policy.select(selected, catalogue=self._catalogue)
            if (
                run.pruning
                or run.cancel_requested
                or run.phase in {"cancelled", "cancel_unconfirmed"}
            ):
                message = "cannot switch model on a stopped or stopping run"
                raise ValueError(message)
            if run.busy:
                message = "run has an in-flight control; retry switching later"
                raise ValueError(message)
            if run.pending_permissions:
                message = "answer pending permissions before switching models"
                raise ValueError(message)
            if run.pending_inputs:
                message = (
                    "answer or dismiss the pending question before switching models"
                )
                raise ValueError(message)
            run.model_switching = True
            run.inflight_controls += 1
            run.controls_drained.clear()
            self._notify(run)
        try:
            await self._request(
                "POST",
                f"/api/session/{run.session_id}/model",
                body={"model": self._model_body(selected)},
            )
            async with run.control_lock:
                previous = run.model
                run.model = selected
                self._record(
                    run,
                    "model.switched",
                    {"previous_model": previous, "model": selected},
                )
                self._notify(run)
        finally:
            async with run.control_lock:
                run.model_switching = False
            await self._finish_control(run)
        return {
            "ok": True,
            "run_id": run.run_id,
            "model": selected,
            "next_turn_only": True,
        }

    async def list_agents(self, directory: Path | None = None) -> list[dict[str, Any]]:
        """Return live agent infos for the server or a project workdir."""
        params = (
            {"location[directory]": str(directory)} if directory is not None else None
        )
        response = await self._request("GET", "/api/agent", params=params)
        items = _as_list(_as_dict(response.json()).get("data"))
        return [_as_dict(item) for item in items if isinstance(item, dict)]

    async def mcp_servers(self, wanted: Iterable[str] = ()) -> dict[str, str]:
        """Names of the MCP servers OpenCode is configured with, and their state.

        While OpenCode starts them, wait for the ``wanted`` ones to connect.
        """
        while True:
            servers = await self._read_mcp_servers()
            if all(
                servers.get(name) == "connected" for name in wanted
            ) or not self._may_be_loading(_MCP_PATH):
                return servers
            await asyncio.sleep(_CATALOGUE_SETTLE_POLL_S)

    async def _read_mcp_servers(self) -> dict[str, str]:
        servers: dict[str, str] = {}
        for item in await self._read_list(_MCP_PATH):
            server = _as_dict(item)
            name = server.get("name")
            state = _as_dict(server.get("status")).get("status")
            if isinstance(name, str):
                servers[name] = state if isinstance(state, str) else "unknown"
        return servers

    async def set_subagents(self, run_id: str, value: object) -> dict[str, Any]:
        """Change whether a run's root session may start subagents.

        The rules replace the session's own permission rules, which only this
        service sets. They apply to subagents started after the change;
        children already working carry on.
        """
        run = self._require_session(run_id)
        if is_codex_session(run.session_id):
            return {
                "ok": False,
                "run_id": run_id,
                "error": "for a run in Codex, subagents can only be set at its start",
            }
        try:
            setting = normalise_subagents(value)
        except ValueError as exc:
            return {"ok": False, "run_id": run_id, "error": str(exc)}
        async with run.subagent_lock:
            if run.pruning or self._runs.get(run_id) is not run:
                return {"ok": False, "run_id": run_id, "error": "run is being deleted"}
            if setting == run.subagents:
                return {
                    "ok": True,
                    "run_id": run_id,
                    "subagents": subagents_payload(setting),
                    "changed": False,
                }
            try:
                await self._request(
                    "PATCH",
                    f"/api/session/{run.session_id}",
                    body={"permissions": subagent_rules(setting)},
                )
            except httpx.HTTPError as exc:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "error": f"OpenCode did not apply the change: {_describe_error(exc)}",
                }
            async with run.control_lock:
                if run.pruning or self._runs.get(run_id) is not run:
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "error": "the run was deleted while the change was applied",
                    }
                run.subagents = setting
                self._record(
                    run, "subagents.changed", {"subagents": subagents_payload(setting)}
                )
                self._notify(run)
        return {
            "ok": True,
            "run_id": run_id,
            "subagents": subagents_payload(setting),
            "changed": True,
        }

    async def child_output(
        self, run_id: str, session_id: str, *, limit_chars: int = 20_000
    ) -> dict[str, Any]:
        """Read the newest report and recent tool calls of one child session.

        Only sessions discovered as the run's children are read. Raises
        ``ValueError`` for an unknown run or a session that is not its child.
        """
        run = self._require_session(run_id)
        if session_id not in run.child_sessions:
            message = f"{session_id} is not a child session of {run_id}"
            raise ValueError(message)
        try:
            response = await self._request(
                "GET",
                f"/api/session/{session_id}/message",
                params={"order": "desc", "limit": str(_CHILD_OUTPUT_MESSAGES)},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == _HTTP_NOT_FOUND:
                message = f"OpenCode no longer has child session {session_id}"
                raise ValueError(message) from exc
            raise
        newest_first = [
            _as_dict(item) for item in _as_list(_as_dict(response.json()).get("data"))
        ]
        text = ""
        for message in newest_first:
            text = _assistant_text_from_messages([message])
            if text:
                break
        tools = [
            event
            for message in reversed(newest_first)
            if message.get("type") == "assistant"
            for event in _tool_events_from_message(message)
        ][-_CHILD_OUTPUT_TOOLS:]
        limit = max(1, limit_chars)
        return {
            "ok": True,
            "run_id": run_id,
            "session_id": session_id,
            "text": text[-limit:],
            "text_chars": len(text),
            "truncated": len(text) > limit,
            "tools": tools,
        }

    async def delete_run(self, run_id: str) -> dict[str, Any]:
        """Delete a stopped run: its OpenCode session tree, then its record.

        OpenCode's own deletion removes the sessions' messages, parts and
        child sessions. It goes ahead only when the tree is idle, owned by
        this run alone and has no pending permission, question or background
        job, as for retention pruning. The run record is removed only after
        that deletion is confirmed, so a refused or failed attempt can be
        repeated. A profile reservation the run still holds (an interrupted
        run keeps one to be resumed) is released. Usage totals per model and
        minute are not per run and stay.
        """
        run = self._runs.get(run_id)
        if run is None:
            return {"ok": False, "run_id": run_id, "error": f"unknown run_id: {run_id}"}
        async with run.control_lock:
            if self._runs.get(run_id) is not run:
                return {"ok": False, "run_id": run_id, "error": "run is already gone"}
            if run.phase not in _PRUNABLE_PHASES:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": run.phase,
                    "error": f"the run is {run.phase}; cancel it before deleting it",
                }
            if elsewhere := self._elsewhere(run):
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": run.phase,
                    "error": elsewhere,
                }
            if not self._safe_to_prune(run):
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": run.phase,
                    "error": (
                        "the run still has unsettled work (a pending permission or "
                        "question, a control or poll in flight, or a deletion under "
                        "way); try again shortly"
                    ),
                }
            run.pruning = True
            self._publish_state_change()
        sessions = run.all_sessions
        try:
            try:
                async with asyncio.timeout(_prune_limit_s(run)):
                    deleted = await self._prune_opencode_verified(run)
            except TimeoutError:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": run.phase,
                    "error": (
                        f"the deletion did not finish within {_prune_limit_s(run):.0f}"
                        " s; some sessions may already be gone. The run record is "
                        "kept: repeat the deletion"
                    ),
                }
            except Exception as exc:  # noqa: BLE001 - report, keep the record
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": run.phase,
                    "error": (
                        f"deleting its sessions failed: {_describe_error(exc)}; the run "
                        "record is kept so the deletion can be repeated"
                    ),
                }
            if not deleted:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "status": run.phase,
                    "error": (
                        "OpenCode could not confirm that the run's sessions are idle, "
                        "owned by this run alone and free of pending work; the run "
                        "record is kept"
                    ),
                }
            sessions = run.all_sessions
            async with run.control_lock:
                if self._store is not None and not await asyncio.to_thread(
                    self._store.delete_run, run_id
                ):
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "status": run.phase,
                        "error": "the run record changed during deletion; try again",
                    }
                self._runs.pop(run_id, None)
                run.removed = True
                for session_id in sessions:
                    if self._session_to_run.get(session_id) == run_id:
                        self._session_to_run.pop(session_id, None)
                reservation, run.profile_use = run.profile_use, None
            if reservation is not None:
                # The run cannot be resumed any more, whatever its phase. Like
                # a terminal release, this outlives the caller and only logs a
                # failure: the reservation stays for reconcile_profile_uses.
                release = asyncio.get_running_loop().create_task(
                    asyncio.to_thread(reservation.release),
                    name=f"subagents-profile-release-{run_id}",
                )
                self._profile_release_tasks.add(release)
                release.add_done_callback(self._profile_release_finished)
            logging.getLogger(__name__).info(
                "Deleted run %s and %d OpenCode session(s) on request",
                run_id,
                len(sessions),
            )
            return {
                "ok": True,
                "run_id": run_id,
                "status": "deleted",
                "sessions_deleted": len(sessions),
            }
        finally:
            async with run.control_lock:
                run.pruning = False
            self._publish_state_change()

    def has_run(self, run_id: str) -> bool:
        """Whether ``run_id`` names a run this controller currently holds."""
        return run_id in self._runs

    def _require_run(self, run_id: str) -> RunState:
        try:
            return self._runs[run_id]
        except KeyError as exc:
            raise ValueError(f"unknown run_id: {run_id}") from exc

    def _elsewhere(self, run: RunState) -> str | None:
        """Why this run's session cannot be reached, if its database is not open."""
        if is_codex_session(run.session_id):
            return (
                None
                if self.codex_enabled
                else "this run's session is in Codex, which is off: its saved output "
                "can be read; configure_service(codex=true) brings the rest back"
            )
        database = self._database_of(run)
        if database == self._database_in_use:
            return None
        remedy = f"a service restart with OPENCODE_DB={shlex.quote(database)}"
        for setting in (DATABASE_SHARED, DATABASE_SEPARATE):
            if _opencode_database(setting) == database:
                remedy = (
                    f"configure_service(opencode_database={setting!r}) and a "
                    "service restart"
                )
        return (
            f"this run's session is in another OpenCode database, {database}: its "
            "saved output can be read, but it cannot be continued, changed or "
            f"deleted without {remedy}"
        )

    def _database_of(self, run: RunState) -> str:
        return run.database or self._usual_database

    def _require_session(self, run_id: str) -> RunState:
        """A known run whose session is in the database in use."""
        run = self._require_run(run_id)
        if elsewhere := self._elsewhere(run):
            raise ValueError(elsewhere)
        return run

    def _record(
        self, run: RunState, kind: str, data: dict[str, Any] | None = None
    ) -> None:
        run.activity.append(
            {
                "seq": run.activity_base + len(run.activity),
                "at": round(time.time(), 3),
                "type": kind,
                **({"data": data} if data else {}),
            }
        )
        if len(run.activity) > _MAX_ACTIVITY:
            dropped = len(run.activity) - _MAX_ACTIVITY
            del run.activity[:dropped]
            run.activity_base += dropped

    def _profile_release_finished(self, task: asyncio.Task[None]) -> None:
        """Observe all background release errors without losing the registry."""
        self._profile_release_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logging.getLogger(__name__).error(
                "Profile-use release failed; reservation remains for reconciliation: %s",
                error,
            )

    async def drain_profile_releases(self) -> None:
        """Wait for already dispatched profile-release jobs to finish."""
        if self._profile_release_tasks:
            await asyncio.gather(*self._profile_release_tasks, return_exceptions=True)

    async def release_unattached_profile(self, reservation: ProfileUse) -> None:
        """Keep safe aborted-call cleanup running after client cancellation."""
        task = asyncio.create_task(
            asyncio.to_thread(reservation.release),
            name="subagents-release-unused-profile",
        )
        self._profile_release_tasks.add(task)
        task.add_done_callback(self._profile_release_finished)
        await asyncio.shield(task)

    def _notify(self, run: RunState, *, preserve_updated_at: bool = False) -> None:
        """Publish a transition, retaining age for archival-only corrections."""
        run.change_generation += 1
        run.changed.set()
        self._persist(run, preserve_updated_at=preserve_updated_at)
        if (
            run.profile_use is None
            or run.busy
            or (run.awaiting_fresh_idle and run.phase != "cancelled")
            or run.pending_permissions
            or run.pending_inputs
            or (
                run.phase not in {"completed", "cancelled"}
                and not (
                    run.phase == "failed"
                    and not (run.error or "").startswith("initial prompt failed;")
                )
            )
        ):
            return
        reservation = run.profile_use
        # The next prompt must acquire a distinct reservation even while the
        # previous terminal release is waiting for a second process's flock.
        run.profile_use = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Synchronous test/maintenance paths do not have an event loop.
            reservation.release()
            return
        task = loop.create_task(
            asyncio.to_thread(reservation.release),
            name=f"subagents-profile-release-{run.run_id}",
        )
        self._profile_release_tasks.add(task)
        task.add_done_callback(self._profile_release_finished)

    async def health(self) -> dict[str, Any]:
        await self._ensure_server()
        assert self._client is not None
        response = await self._client.get("/api/info")
        response.raise_for_status()
        return _as_dict(response.json())

    async def _stop_server(self) -> None:
        """Tear down one OpenCode server generation without closing the controller."""
        drain_task = self._drain_task
        self._drain_task = None
        if (
            drain_task is not None
            and drain_task is not asyncio.current_task()
            and not drain_task.done()
        ):
            drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain_task

        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

        process = self._process
        self._process = None
        if process is not None:
            if process.returncode is None:
                _signal_group(process, signal.SIGTERM)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=2.0)
            # Whatever is left of the group goes now, the backend included,
            # also when the backend died on its own. Its group ID is not
            # reused while any member lives.
            _signal_group(process, signal.SIGKILL)
            await process.wait()

        self._base_url = None
        self._password = None
        if process is not None:
            self._publish_state_change()

    def begin_closing(self) -> None:
        """Start nothing new, and let every waiting call return."""
        self._closing = True
        self._publish_state_change()
        for run in self._runs.values():
            run.changed.set()

    async def close(self) -> None:
        # Stop the service-owned background task *before* holding the startup
        # lock; a monitoring refresh may itself be waiting for that lock.
        self.begin_closing()
        monitor = self._monitor_task
        pruning = self._prune_task
        self._monitor_task = None
        self._prune_task = None
        for task in (monitor, pruning):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.drain_profile_releases()
        async with self._start_lock:
            tasks: list[asyncio.Task[Any]] = []
            for run in self._runs.values():
                tasks.extend(
                    cast("asyncio.Task[Any]", task)
                    for task in (
                        run.poll_task,
                        run.reconcile_task,
                        run.retry_task,
                        run.stall_task,
                    )
                    if task is not None and not task.done()
                )
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self._codex.close()
            await self._stop_server()
        # Poll/control cancellations can enqueue a late release after our
        # first drain. Collect those tasks before the event loop exits.
        await self.drain_profile_releases()

    def _terminate_process_sync(self) -> None:
        process = self._process
        if process is not None:
            if process.returncode is None:
                _signal_group(process, signal.SIGTERM)
                time.sleep(0.5)
            _signal_group(process, signal.SIGKILL)
