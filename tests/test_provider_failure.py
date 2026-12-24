# pyright: reportPrivateUsage=false
"""Provider failures (e.g. exhausted quota) end runs with an actionable error."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import (
    OpenCodeController,
    RunState,
    _latest_turn_error,
    _turn_failure,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# Shape recorded by OpenCode 2.3 when the OpenCode Go weekly quota is spent.
QUOTA_ERROR = {
    "type": "provider.go-limit",
    "message": "OpenCode Go weekly usage limit reached. Switch to a free model.",
    "status": 429,
    "response": {"body": '{"error":{"message":"see https://example.test/ws_secret"}}'},
    "retryAfterMs": 5_790_000,
}
FAILED_AT_MS = 1_795_991_010_674  # 2026-11-29T22:23:30Z
MESSAGES: list[dict[str, Any]] = [
    {"id": "msg_user", "type": "user", "time": {"created": FAILED_AT_MS - 900}},
    {
        "id": "msg_assistant",
        "type": "assistant",
        "finish": "error",
        "content": [],
        "error": QUOTA_ERROR,
        "time": {"created": FAILED_AT_MS - 700, "completed": FAILED_AT_MS - 5},
    },
    {
        "id": "msg_idle",
        "type": "idle",
        "outcome": "failed",
        "error": QUOTA_ERROR,
        "time": {"created": FAILED_AT_MS},
    },
]
# Plan mode queues this reminder; after a failed turn nothing consumes it.
STRANDED_REMINDER: dict[str, Any] = {
    "id": "msg_reminder",
    "type": "synthetic",
    "payload": {},
}


class Reply:
    """Decoded native response."""

    def __init__(self, data: object) -> None:
        """Keep decoded JSON."""
        self.data = data

    def json(self) -> object:
        """Return the envelope."""
        return self.data


def _controller(inbox: list[dict[str, Any]]) -> tuple[OpenCodeController, RunState]:
    controller = OpenCodeController("opencode", "opencode-go/deepseek-v4.1-flash")
    run = RunState("run_quota", "ses_quota", None, "plan")  # type: ignore[arg-type]
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(method: str, url: str, **_: Any) -> Reply:  # noqa: ANN401
        assert method == "GET"
        if url == "/api/session/active":
            return Reply({"data": {}})
        if url.endswith("/permission"):
            return Reply({"data": []})
        if url == "/api/experimental/job":
            return Reply({"data": []})
        if url.endswith("/inbox"):
            return Reply({"data": inbox})
        if url.endswith("/message"):
            return Reply({"data": list(reversed(MESSAGES)), "cursor": {}})
        if url == f"/api/session/{run.session_id}":
            return Reply({"data": {"id": run.session_id, "outcome": "failed"}})
        message = f"unexpected request {url}"
        raise AssertionError(message)

    controller._request = request  # type: ignore[method-assign]
    return controller, run


def test_turn_failure_reports_reason_retry_time_and_next_steps() -> None:
    """The error names the provider reason and when to retry, without raw bodies."""
    text = _turn_failure(MESSAGES)
    assert text is not None
    assert text.startswith("OpenCode Go weekly usage limit reached.")
    assert "[provider.go-limit, HTTP 429]" in text
    assert "retry after 2026-11-30T00:00:01Z" in text
    assert "switch_agent_model" in text
    assert "example.test" not in text
    assert "ws_secret" not in text


def test_turn_failure_ignores_earlier_failures_and_successes() -> None:
    """Only the latest turn's failure is described."""
    succeeded = [*MESSAGES, {"id": "u2", "type": "user"}, {"type": "idle"}]
    assert _turn_failure([*succeeded[:-1], {"type": "idle", "outcome": "ok"}]) is None
    assert _turn_failure([*MESSAGES, {"id": "u2", "type": "user"}]) is None
    bare = [{"type": "idle", "outcome": "failed"}]
    assert _turn_failure(bare) is None


@pytest.mark.asyncio
async def test_stranded_synthetic_reminder_does_not_keep_failed_run_running() -> None:
    """A quota failure in Plan mode ends the run with the provider's reason."""
    controller, run = _controller([STRANDED_REMINDER])
    await controller._poll(run)
    assert run.phase == "failed"
    assert run.error is not None
    assert "weekly usage limit" in run.error
    snapshot = controller.get(run.run_id)
    assert snapshot["ok"] is False
    assert "provider.go-limit" in snapshot["error"]


@pytest.mark.asyncio
async def test_queued_user_prompt_still_counts_as_pending_work() -> None:
    """Real queued prompts keep the run running even after a failed turn."""
    queued = {"id": "msg_next", "type": "user", "payload": {"text": "retry"}}
    controller, run = _controller([STRANDED_REMINDER, queued])
    await controller._poll(run)
    assert run.phase == "running"
    assert run.error is None


def test_turn_failure_gives_a_short_retry_time_to_the_second() -> None:
    """A retry-after of a few seconds must not read as a minute-long wait."""
    error = {"type": "provider.rate-limit", "status": 429, "retryAfterMs": 4_700}
    at_ms = 1_795_991_010_000  # 2026-11-29T22:23:30Z
    messages: list[dict[str, Any]] = [
        {"id": "u", "type": "user"},
        {
            "id": "i",
            "type": "idle",
            "outcome": "failed",
            "error": error,
            "time": {"created": at_ms},
        },
    ]
    text = _turn_failure(messages)
    assert text is not None
    assert "retry after 2026-11-29T22:23:35Z" in text


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        ({"type": "provider.rate-limit", "status": 429, "retryAfterMs": 4700}, True),
        ({"type": "provider.rate-limit"}, True),
        ({"type": "unknown", "status": 429}, True),
        ({"type": "provider.error", "status": 500}, True),
        ({"type": "provider.error", "status": 502}, True),
        ({"type": "provider.error", "status": 503}, True),
        ({"type": "provider.error", "status": 529}, True),
        ({"type": "unknown", "message": "Failed to execute statement"}, True),
        (QUOTA_ERROR, False),
        ({"type": "provider.quota-exceeded", "status": 429}, False),
        ({"type": "provider.billing", "status": 402}, False),
        ({"type": "provider.auth", "status": 401}, False),
        ({"type": "provider.error", "status": 401}, False),
        ({"type": "provider.error", "status": 400}, False),
        ({"type": "provider.error", "status": 404}, False),
        ({"type": "provider.context-overflow", "status": 400}, False),
        (
            {
                "type": "provider.rate-limit",
                "status": 429,
                "message": "You exceeded your current quota, check billing",
            },
            False,
        ),
        (
            {
                "type": "unknown",
                "status": 429,
                "response": {"body": '{"error":{"code":"insufficient_quota"}}'},
            },
            False,
        ),
        ({"type": "unknown", "message": "boom"}, False),
    ],
)
def test_only_transient_provider_errors_are_retryable(
    error: dict[str, Any], *, transient: bool
) -> None:
    """Rate limits and server hiccups retry; quota, billing and auth never do."""
    failure = _latest_turn_error(
        [{"id": "i", "type": "idle", "outcome": "failed", "error": error}]
    )
    assert failure is not None
    assert failure.transient is transient


# --- automatic recovery -----------------------------------------------------

MODEL = "azure-foundry/deepseek-v4.1-flash-1017"
FALLBACK = "opencode-go/deepseek-v4.1-flash"
RATE_LIMIT_MS = 1_500


def _rate_limit(retry_after_ms: int | None = RATE_LIMIT_MS) -> dict[str, Any]:
    error: dict[str, Any] = {"type": "provider.rate-limit", "status": 429}
    if retry_after_ms is not None:
        error["retryAfterMs"] = retry_after_ms
    return error


class Session:
    """One scripted OpenCode session: each continuation turn plays the next result.

    A script item is an error object (the turn fails with it) or ``None``
    (the turn succeeds).
    """

    def __init__(
        self, first_error: dict[str, Any], script: list[dict[str, Any] | None]
    ) -> None:
        """Start with one failed turn and queue the results of later turns."""
        self.messages: list[dict[str, Any]] = []
        self.script = list(script)
        self.prompts: list[str] = []
        self.model_posts: list[dict[str, Any]] = []
        self.interrupts = 0
        self._clock = 0.0
        self._counter = 0
        self._turn(first_error)

    def _stamp(self) -> float:
        self._clock = max(self._clock + 1, time.time() * 1000)
        return self._clock

    def _next(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._counter}"

    def _turn(self, error: dict[str, Any] | None) -> dict[str, Any]:
        user = {
            "id": self._next("msg_user"),
            "type": "user",
            "time": {"created": self._stamp()},
        }
        self.messages.append(user)
        if error is None:
            self.messages.append(
                {
                    "id": self._next("msg_assistant"),
                    "type": "assistant",
                    "content": [{"type": "text", "text": "finished"}],
                    "time": {"created": self._stamp()},
                }
            )
            idle: dict[str, Any] = {"outcome": "succeeded"}
        else:
            idle = {"outcome": "failed", "error": error}
        self.messages.append(
            {
                "id": self._next("msg_idle"),
                "type": "idle",
                "time": {"created": self._stamp()},
                **idle,
            }
        )
        return user

    @property
    def outcome(self) -> str:
        """The session's latest outcome."""
        return str(self.messages[-1].get("outcome"))

    def prompt(self, text: str) -> dict[str, Any]:
        """Admit a prompt: it starts the next scripted turn."""
        self.prompts.append(text)
        user = self._turn(self.script.pop(0) if self.script else None)
        return {
            "id": user["id"],
            "type": "user",
            "timeCreated": user["time"]["created"],
        }


def _model_list(prices: dict[str, float] | None) -> Reply:
    """The model list OpenCode would report; without prices it cannot be read."""
    if prices is None:
        message = "model list unavailable"
        raise httpx.ConnectError(message)
    return Reply(
        {
            "data": [
                {
                    "providerID": model.partition("/")[0],
                    "id": model.partition("/")[2],
                    "enabled": True,
                    "variants": [{"id": "max"}],
                    "cost": [{"input": price, "output": price}],
                }
                for model, price in prices.items()
            ]
        }
    )


def _attach(
    controller: OpenCodeController,
    sessions: dict[str, Session],
    prices: dict[str, float] | None = None,
) -> None:
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(  # noqa: PLR0911
        method: str,
        url: str,
        *,
        body: dict[str, Any] | None = None,
        **_: Any,  # noqa: ANN401
    ) -> Reply:
        if url == "/api/session/active":
            return Reply({"data": {}})
        if url == "/api/experimental/job":
            return Reply({"data": []})
        if url == "/api/model":
            return _model_list(prices)
        found = re.fullmatch(r"/api/session/([^/]+)(?:/(\w+))?", url)
        assert found is not None, url
        session = sessions[found.group(1)]
        part = found.group(2)
        if part in {"permission", "form", "inbox"}:
            return Reply({"data": []})
        if part == "message":
            return Reply({"data": list(reversed(session.messages)), "cursor": {}})
        if part == "prompt":
            assert method == "POST"
            assert body is not None
            return Reply({"data": session.prompt(body["text"])})
        if part == "model":
            assert body is not None
            session.model_posts.append(body["model"])
            return Reply({"data": {}})
        if part == "interrupt":
            session.interrupts += 1
            return Reply({"data": {"interrupted": False}})
        assert part is None, url
        return Reply({"data": {"id": found.group(1), "outcome": session.outcome}})

    controller._request = request  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real waiting short and deterministic."""
    monkeypatch.setattr(controller_module, "_RETRY_JITTER_S", (0.0, 0.0))
    monkeypatch.setattr(
        controller_module, "_RETRY_BACKOFF_S", (0.05, 0.1, 0.15, 0.2, 0.25)
    )


def _recovering(
    tmp_path: Path,
    session: Session,
    *,
    fallbacks: tuple[str, ...] = (),
    name: str = "run_retry",
    prices: dict[str, float] | None = None,
) -> tuple[OpenCodeController, RunState]:
    controller = OpenCodeController(
        "opencode",
        MODEL,
        state_path=tmp_path / "state.sqlite3",
        allowed_models=[MODEL, *fallbacks],
        catalogue_settle_s=0,
    )
    controller.model_policy.fallbacks = fallbacks
    run = RunState(name, f"ses_{name}", Path(), "build", model=MODEL)
    controller._runs[run.run_id] = run
    _attach(controller, {run.session_id: session}, prices)
    return controller, run


async def _drive(
    controller: OpenCodeController,
    run: RunState,
    done: Callable[[], bool],
    timeout_s: float = 8.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not done():
        await controller._poll(run)
        if time.monotonic() > deadline:
            message = f"timed out in phase {run.phase}: {run.error}"
            raise AssertionError(message)
        await asyncio.sleep(0.02)


def _events(run: RunState, kind: str) -> list[dict[str, Any]]:
    return [item for item in run.activity if item["type"] == kind]


@pytest.mark.asyncio
async def test_rate_limit_is_retried_after_its_retry_after(tmp_path: Path) -> None:
    """A 429 with a short retry-after keeps the run going and resumes it."""
    began = time.time()
    session = Session(_rate_limit(), [None])
    controller, run = _recovering(tmp_path, session)
    await controller._poll(run)
    # Not failed: the run waits, and says so.
    assert run.phase == "running"
    assert run.error is None
    snapshot = controller.get(run.run_id)
    assert snapshot["ok"] is True
    assert snapshot["status"] == "running"
    assert snapshot["retry"]["attempt"] == 1
    assert snapshot["retry"]["kind"] == "retry"
    assert session.prompts == []
    (scheduled,) = _events(run, "turn.retry")
    assert scheduled["data"]["attempt"] == 1
    assert scheduled["data"]["reason"] == "provider.rate-limit, HTTP 429"
    await _drive(controller, run, lambda: run.phase == "completed")
    assert time.time() - began >= RATE_LIMIT_MS / 1000 * 0.9
    assert session.prompts == [controller_module._RETRY_CONTINUATION_PROMPT]
    assert run.result == "finished"
    assert _events(run, "turn.retry_sending")
    assert _events(run, "turn.retry_recovered")
    assert run.retry_due_at is None
    assert run.retry_history == []


@pytest.mark.asyncio
async def test_backoff_applies_without_a_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no retry-after the waits grow along the backoff schedule."""
    monkeypatch.setattr(controller_module, "_RETRY_BACKOFF_S", (0.2, 0.4, 0.8))
    session = Session(_rate_limit(None), [_rate_limit(None), None])
    controller, run = _recovering(tmp_path, session)
    await _drive(controller, run, lambda: run.phase == "completed")
    delays = [item["data"]["delay_s"] for item in _events(run, "turn.retry")]
    assert delays == [0.2, 0.4]
    assert len(session.prompts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        {"type": "provider.error", "status": 503, "message": "overloaded"},
        {"type": "unknown", "message": "Failed to execute statement"},
    ],
)
async def test_server_errors_are_retried_too(
    tmp_path: Path, error: dict[str, Any]
) -> None:
    """A 503 and OpenCode's internal storage error are transient."""
    session = Session(error, [None])
    controller, run = _recovering(tmp_path, session)
    await _drive(controller, run, lambda: run.phase == "completed")
    assert len(session.prompts) == 1


@pytest.mark.asyncio
async def test_quota_error_is_never_retried(tmp_path: Path) -> None:
    """provider.go-limit is not waited out; the same provider cannot help."""
    session = Session(QUOTA_ERROR, [None])
    same_provider = "azure-foundry/other-model"
    controller, run = _recovering(tmp_path, session, fallbacks=(same_provider,))
    await controller._poll(run)
    assert run.phase == "failed"
    assert run.error is not None
    assert "provider.go-limit" in run.error
    assert "Automatic recovery" not in run.error
    assert session.prompts == []
    assert session.model_posts == []
    assert not _events(run, "turn.retry")


@pytest.mark.asyncio
async def test_quota_error_switches_to_another_provider_at_once(
    tmp_path: Path,
) -> None:
    """A used-up quota skips the retries and moves to another provider's model."""
    session = Session(QUOTA_ERROR, [None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    await _drive(controller, run, lambda: run.phase == "completed")
    assert not _events(run, "turn.retry")
    assert run.model == FALLBACK
    assert run.fallbacks_used == 1
    assert len(session.prompts) == 1


NO_ROUTE = {"type": "provider.no-route", "status": 503, "message": "no route"}
FREE = "opencode-go/savant-free#max"
PAID = "opencode-go/other-paid"
GO_PRICES = {FALLBACK: 0.15, PAID: 0.07, FREE.partition("#")[0]: 0.0}


@pytest.mark.parametrize(
    ("error", "prices", "expected"),
    [
        # The quota covers the provider's paid models only.
        (QUOTA_ERROR, GO_PRICES, FREE),
        # All zero: this provider reports no prices, so zero does not mean free.
        (QUOTA_ERROR, dict.fromkeys(GO_PRICES, 0.0), MODEL),
        # Prices unknown: all of the provider's models count as paid.
        (QUOTA_ERROR, None, MODEL),
    ],
)
@pytest.mark.asyncio
async def test_a_used_up_quota_leaves_the_providers_free_models(
    tmp_path: Path,
    error: dict[str, Any],
    prices: dict[str, float] | None,
    expected: str,
) -> None:
    session = Session(error, [None])
    controller, run = _recovering(
        tmp_path, session, fallbacks=(PAID, FREE, MODEL, FALLBACK), prices=prices
    )
    run.model = FALLBACK
    await _drive(controller, run, lambda: run.phase == "completed")
    assert run.model == expected
    assert run.fallbacks_used == 1


@pytest.mark.asyncio
async def test_a_routing_failure_rules_out_free_models_too(tmp_path: Path) -> None:
    """Known to be free or not, they are behind the same broken route."""
    session = Session(NO_ROUTE, [None])
    controller, run = _recovering(
        tmp_path, session, fallbacks=(FREE, MODEL), prices=GO_PRICES
    )
    run.model = FALLBACK
    await controller.model_catalogue()
    assert FREE.partition("#")[0] in controller._free_models
    await _drive(controller, run, lambda: run.phase == "completed")
    assert run.model == MODEL


@pytest.mark.asyncio
async def test_stale_prices_are_read_again_or_dropped(tmp_path: Path) -> None:
    """A model that was free a while ago may cost something now."""
    session = Session(QUOTA_ERROR, [None])
    prices: dict[str, float] = dict(GO_PRICES)
    controller, run = _recovering(
        tmp_path, session, fallbacks=(FREE, MODEL), prices=prices
    )
    run.model = FALLBACK
    failure = controller_module._TurnError(QUOTA_ERROR, "msg_1", None)
    await controller.model_catalogue()
    assert controller._fallback_candidates(run, failure) == [FREE, MODEL]
    prices[FREE.partition("#")[0]] = 0.5
    controller._catalogue_expires_at = 0.0
    await controller._learn_prices(run, failure)
    assert controller._fallback_candidates(run, failure) == [MODEL]

    prices[FREE.partition("#")[0]] = 0.0
    controller._catalogue_expires_at = 0.0
    await controller._learn_prices(run, failure)
    assert controller._fallback_candidates(run, failure) == [FREE, MODEL]
    _attach(controller, {run.session_id: session}, None)
    controller._catalogue_expires_at = 0.0
    await controller._learn_prices(run, failure)
    assert controller._fallback_candidates(run, failure) == [MODEL]


@pytest.mark.asyncio
async def test_a_quota_used_up_before_a_restart_still_leaves_free_models(
    tmp_path: Path,
) -> None:
    """The prices are not saved, so a later failure of any kind reads them."""
    session = Session(QUOTA_ERROR, [None])
    controller, run = _recovering(
        tmp_path, session, fallbacks=(FALLBACK, FREE), prices=GO_PRICES
    )
    run.model = "vendor/other-model"
    provider = FREE.partition("/")[0]
    run.fallback_ruled_out = {f"{provider}/{controller_module._PAID_MODELS}"}
    failure = controller_module._TurnError(_rate_limit(None), "msg_1", None)
    assert not failure.quota_spent
    await controller._learn_prices(run, failure)
    assert controller._fallback_candidates(run, failure) == [FREE]


@pytest.mark.asyncio
async def test_a_free_models_own_limit_leaves_the_paid_ones(tmp_path: Path) -> None:
    session = Session(QUOTA_ERROR, [None])
    controller, run = _recovering(
        tmp_path, session, fallbacks=(FREE, PAID, MODEL), prices=GO_PRICES
    )
    run.model = FREE
    await _drive(controller, run, lambda: run.phase == "completed")
    assert run.model == PAID


@pytest.mark.asyncio
async def test_a_switch_after_a_restart_still_knows_the_free_models(
    tmp_path: Path,
) -> None:
    """Prices are not saved: the switch reads them again before choosing."""
    session = Session(QUOTA_ERROR, [None])
    controller, run = _recovering(
        tmp_path, session, fallbacks=(FREE, MODEL), prices=GO_PRICES
    )
    run.model = FALLBACK
    failure = controller_module._TurnError(QUOTA_ERROR, "msg_1", None)
    assert controller._catalogue is None
    assert await controller._switch_to_fallback(run, failure) == FREE


@pytest.mark.asyncio
async def test_a_routing_error_switches_before_retrying(tmp_path: Path) -> None:
    """A 503 no-route is a routing failure first, a passing error second."""
    session = Session(NO_ROUTE, [None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    await _drive(controller, run, lambda: run.phase == "completed")
    assert not _events(run, "turn.retry")
    assert run.model == FALLBACK


@pytest.mark.asyncio
async def test_a_runs_own_chain_replaces_the_services(tmp_path: Path) -> None:
    """fallback_models on the run wins; an empty chain means no fallback."""
    session = Session(QUOTA_ERROR, [None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    run.fallback_models = ()
    await controller._poll(run)
    assert run.phase == "failed"
    assert session.model_posts == []


@pytest.mark.asyncio
async def test_exhausted_retries_switch_to_the_fallback_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the last retry fails, the first fallback model gets one more go."""
    monkeypatch.setattr(controller_module, "_RETRY_MAX_ATTEMPTS", 2)
    session = Session(_rate_limit(None), [_rate_limit(None), _rate_limit(None), None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    await _drive(controller, run, lambda: run.phase == "completed")
    assert len(session.prompts) == 3
    assert [body["id"] for body in session.model_posts] == ["deepseek-v4.1-flash"]
    assert run.model == FALLBACK
    (switch,) = _events(run, "turn.fallback")
    assert switch["data"] == {
        "from": MODEL,
        "to": FALLBACK,
        "reason": "provider.rate-limit, HTTP 429",
    }
    assert len(_events(run, "turn.retry")) == 2


@pytest.mark.asyncio
async def test_exhaustion_without_a_fallback_fails_naming_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing to fall back on, the error lists each retry that was made."""
    monkeypatch.setattr(controller_module, "_RETRY_MAX_ATTEMPTS", 2)
    session = Session(_rate_limit(None), [_rate_limit(None), _rate_limit(None)])
    controller, run = _recovering(tmp_path, session)
    await _drive(controller, run, lambda: run.phase == "failed")
    assert len(session.prompts) == 2
    assert run.error is not None
    assert "retry 1 after" in run.error
    assert "retry 2 after" in run.error
    assert "retries exhausted (2 retries used)" in run.error
    assert "provider.rate-limit" in run.error
    snapshot = controller.get(run.run_id)
    assert snapshot["ok"] is False
    # The failure is final: more polls change nothing.
    await controller._poll(run)
    assert len(session.prompts) == 2


@pytest.mark.asyncio
async def test_failing_fallback_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback is tried once; its failure is final and is named."""
    monkeypatch.setattr(controller_module, "_RETRY_MAX_ATTEMPTS", 1)
    session = Session(_rate_limit(None), [_rate_limit(None), _rate_limit(None)])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    await _drive(controller, run, lambda: run.phase == "failed")
    assert len(session.prompts) == 2
    assert run.error is not None
    assert f"switched to fallback model {FALLBACK}" in run.error


@pytest.mark.asyncio
async def test_retry_after_beyond_the_cap_is_not_waited_for(tmp_path: Path) -> None:
    """A provider asking for an hour does not hold the run for an hour."""
    session = Session(_rate_limit(3_600_000), [None])
    controller, run = _recovering(tmp_path, session)
    await controller._poll(run)
    assert run.phase == "failed"
    assert run.error is not None
    assert "over the 300 s limit" in run.error
    assert session.prompts == []


@pytest.mark.asyncio
async def test_cancel_during_the_wait_cancels_the_retry(tmp_path: Path) -> None:
    """cancel_agent stops a pending retry: no continuation is ever sent."""
    session = Session(_rate_limit(60_000), [None])
    controller, run = _recovering(tmp_path, session)
    await controller._poll(run)
    assert run.retry_due_at is not None
    task = run.retry_task
    assert task is not None
    result = await controller.cancel(run.run_id)
    assert result["status"] == "cancelled"
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()
    assert run.retry_due_at is None
    assert _events(run, "turn.retry_cancelled")
    assert session.prompts == []
    assert "retry" not in controller.get(run.run_id)


@pytest.mark.asyncio
async def test_message_during_the_wait_replaces_the_continuation(
    tmp_path: Path,
) -> None:
    """An orchestrator's message is sent instead of, not after, the continuation."""
    session = Session(_rate_limit(60_000), [None])
    controller, run = _recovering(tmp_path, session)
    await controller._poll(run)
    assert run.retry_due_at is not None
    result = await controller.message(run.run_id, "Use the other approach.", "queue")
    assert result["ok"] is True
    assert run.retry_due_at is None
    assert _events(run, "turn.retry_replaced")
    await _drive(controller, run, lambda: run.phase == "completed")
    assert session.prompts == ["Use the other approach."]
    assert run.retry_attempts == 0


@pytest.mark.asyncio
async def test_restart_during_the_wait_resumes_without_sending_twice(
    tmp_path: Path,
) -> None:
    """A restored run re-arms its retry on recovery and sends one continuation."""
    session = Session(_rate_limit(), [None])
    first, run = _recovering(tmp_path, session)
    # The process dies before the retry fires, however slow this machine is.
    first._dispatch_retry = AsyncMock()  # type: ignore[method-assign]
    await first._poll(run)
    assert run.retry_due_at is not None
    assert run.retry_task is not None
    run.retry_task.cancel()
    await asyncio.sleep(RATE_LIMIT_MS / 1000 + 0.1)
    assert session.prompts == []

    second = OpenCodeController(
        "opencode", MODEL, state_path=tmp_path / "state.sqlite3", allowed_models=[MODEL]
    )
    _attach(second, {run.session_id: session})
    restored = second._runs[run.run_id]
    assert restored.phase == "interrupted"
    assert restored.retry_due_at == run.retry_due_at
    assert restored.retry_attempts == 1
    # recover_run: one refresh re-arms the retry.
    snapshot = await second.wait(run.run_id, wait_seconds=0)
    assert snapshot["status"] == "running"
    await _drive(second, restored, lambda: restored.phase == "completed")
    assert session.prompts == [controller_module._RETRY_CONTINUATION_PROMPT]


@pytest.mark.asyncio
async def test_restart_after_the_continuation_went_out_does_not_resend(
    tmp_path: Path,
) -> None:
    """If the old process sent the prompt but died before recording it, no repeat."""
    session = Session(_rate_limit(), [None])
    first, run = _recovering(tmp_path, session)
    first._dispatch_retry = AsyncMock()  # type: ignore[method-assign]
    await first._poll(run)
    assert run.retry_task is not None
    run.retry_task.cancel()
    # The prompt reached OpenCode, which finished the turn.
    session.prompt(controller_module._RETRY_CONTINUATION_PROMPT)

    second = OpenCodeController(
        "opencode", MODEL, state_path=tmp_path / "state.sqlite3", allowed_models=[MODEL]
    )
    _attach(second, {run.session_id: session})
    restored = second._runs[run.run_id]
    await _drive(second, restored, lambda: restored.phase == "completed")
    assert len(session.prompts) == 1
    assert restored.retry_due_at is None


@pytest.mark.asyncio
async def test_rate_limited_model_cools_down_for_other_runs(tmp_path: Path) -> None:
    """A run hitting a 429 later makes another run on the model wait as well."""
    slow = Session(_rate_limit(1000), [None])
    quick = Session(_rate_limit(None), [None])
    controller, run_a = _recovering(tmp_path, slow, name="run_a")
    run_b = RunState("run_b", "ses_run_b", Path(), "build", model=MODEL)
    controller._runs[run_b.run_id] = run_b
    _attach(controller, {run_a.session_id: slow, run_b.session_id: quick})
    await controller._poll(run_a)
    # Read now: a slow second poll can outlast the wait, which clears it.
    due_a = run_a.retry_due_at
    assert due_a is not None
    await controller._poll(run_b)
    assert run_b.retry_due_at is not None
    # Its own backoff alone is 0.05 s; the shared cool-down is 1 s.
    assert run_b.retry_due_at >= due_a
    await asyncio.gather(
        _drive(controller, run_a, lambda: run_a.phase == "completed"),
        _drive(controller, run_b, lambda: run_b.phase == "completed"),
    )


@pytest.mark.asyncio
async def test_a_run_switches_model_at_most_twice(tmp_path: Path) -> None:
    """Two quota failures switch twice; the third ends the run."""
    third = "vendor/third-model"
    session = Session(QUOTA_ERROR, [QUOTA_ERROR, QUOTA_ERROR, None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK, third))
    await _drive(controller, run, lambda: run.phase in {"failed", "completed"})
    assert controller_module.MAX_FALLBACKS_PER_RUN == 2
    assert [body["id"] for body in session.model_posts] == [
        "deepseek-v4.1-flash",
        "third-model",
    ]
    assert run.fallbacks_used == 2
    assert run.phase == "failed"


@pytest.mark.asyncio
async def test_run_agent_gives_the_run_its_own_chain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """fallback_models on run_agent reaches the run, and none disables it."""
    from subcontractor import server  # noqa: PLC0415

    controller = OpenCodeController(
        "opencode",
        MODEL,
        state_path=tmp_path / "state" / "runs.db",
        allowed_models=[MODEL, FALLBACK],
    )
    created: list[str] = []

    async def request(method: str, path: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        del kwargs
        created.append(f"ses_{len(created)}")
        return httpx.Response(
            200,
            json={"data": {"id": created[-1]}},
            request=httpx.Request(method, f"http://127.0.0.1:1{path}"),
        )

    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(
        server, "_effective_model_for_agent", AsyncMock(return_value=MODEL)
    )
    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", request)
    monkeypatch.setattr(controller, "_post_prompt", AsyncMock(return_value={}))
    for chain, expected in ((FALLBACK, (FALLBACK,)), ("none", ())):
        response = json.loads(
            await server.run_agent(
                "Task", str(tmp_path), agent="build", wait_s=0, fallback_models=chain
            )
        )
        assert response["ok"] is True
        assert controller._runs[response["run_id"]].fallback_models == expected
    refused = json.loads(
        await server.run_agent(
            "Task", str(tmp_path), agent="build", fallback_models="vendor/unlisted"
        )
    )
    assert refused["ok"] is False
    assert "not allowed" in refused["error"]
    assert len(created) == 2  # refused before a session was created


@pytest.mark.asyncio
async def test_a_fallback_never_returns_to_what_already_failed(tmp_path: Path) -> None:
    """A chain listing the starting model, or its provider, moves on instead."""
    third = "vendor/third-model"
    session = Session(QUOTA_ERROR, [QUOTA_ERROR, None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK, third))
    same_provider = f"{MODEL.partition('/')[0]}/other-model"
    run.fallback_models = (MODEL, same_provider, FALLBACK, third)
    await _drive(controller, run, lambda: run.phase in {"failed", "completed"})
    assert run.phase == "completed"
    assert run.model == third
    # What was ruled out outlasts a restart, like the switches used.
    controller._persist(run)
    restarted = OpenCodeController(
        "opencode", MODEL, state_path=tmp_path / "state.sqlite3"
    )
    saved = restarted._runs[run.run_id]
    assert {MODEL, FALLBACK} <= saved.fallback_ruled_out
    assert saved.fallback_ruled_out == run.fallback_ruled_out
    assert saved.fallbacks_used == 2


def test_a_variant_of_the_failed_model_is_not_a_fallback(tmp_path: Path) -> None:
    """Another reasoning effort of a rate-limited model shares its limit."""
    session = Session(_rate_limit(None), [None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    run.model = f"{MODEL}#max"
    run.fallback_models = (MODEL, f"{MODEL}#high", FALLBACK)
    failure = controller_module._TurnError(_rate_limit(None), "msg_1", None)
    assert controller._fallback_candidates(run, failure) == [FALLBACK]


@pytest.mark.parametrize(
    ("error", "charged"),
    [
        (ValueError("run has an in-flight control"), 0),
        (httpx.ConnectError("refused"), 0),
        (httpx.ReadTimeout("response lost"), 1),
    ],
)
@pytest.mark.asyncio
async def test_a_switch_that_may_have_happened_uses_the_budget(
    tmp_path: Path, error: Exception, charged: int
) -> None:
    """Only a switch that certainly did not happen is refunded."""
    session = Session(QUOTA_ERROR, [None])
    controller, run = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    controller.switch_run_model = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    failure = controller_module._TurnError(QUOTA_ERROR, "msg_1", None)
    assert await controller._switch_to_fallback(run, failure) is None
    assert run.fallbacks_used == charged


@pytest.mark.asyncio
async def test_a_runs_chain_must_name_allowed_models(tmp_path: Path) -> None:
    """run_agent's fallback_models are parsed and checked against the policy."""
    from subcontractor import server  # noqa: PLC0415

    assert server._parse_fallbacks(None) is None
    assert server._parse_fallbacks(" none ") == ()
    assert server._parse_fallbacks("a/b, c/d#max") == ("a/b", "c/d#max")
    session = Session(QUOTA_ERROR, [None])
    controller, _ = _recovering(tmp_path, session, fallbacks=(FALLBACK,))
    assert await controller.check_fallback_models((FALLBACK, FALLBACK)) == (FALLBACK,)
    with pytest.raises(ValueError, match="not allowed"):
        await controller.check_fallback_models(("vendor/unlisted",))
