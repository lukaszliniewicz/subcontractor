# pyright: reportPrivateUsage=false
"""Initial prompt failures: name the error, and fail only on real evidence."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import (
    _INITIAL_PROMPT_ADMISSION_GRACE_S,
    _PROMPT_TIMEOUT_S,
    OpenCodeController,
)
from subcontractor.profile_store import ProfileStore
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path

SESSION = "ses_initial"


def _reply(path: str, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200, json=payload, request=httpx.Request("GET", "http://127.0.0.1:1" + path)
    )


class FakeBackend:
    """Native v2 routes for one root session, with adjustable visible state."""

    def __init__(self) -> None:
        """Start with an idle session that has no messages."""
        self.messages: list[dict[str, Any]] = []
        self.active = False

    async def request(
        self,
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        """Answer one controller request from the current fake state."""
        if method == "POST" and path == "/api/session":
            return _reply(path, {"data": {"id": SESSION}})
        assert method == "GET", path
        if path == "/api/experimental/job":
            return _reply(path, {"data": []})
        if path == "/api/session/active":
            return _reply(path, {"data": {SESSION: "busy"} if self.active else {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == f"/api/session/{SESSION}":
            return _reply(path, {"data": {"id": SESSION}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(self.messages)), "cursor": {}})
        raise AssertionError(path)


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", f"http://127.0.0.1:1/api/session/{SESSION}/prompt")
    return httpx.HTTPStatusError(
        "status", request=request, response=httpx.Response(status, request=request)
    )


async def _launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: BaseException,
) -> tuple[OpenCodeController, FakeBackend, ProfileStore, dict[str, Any]]:
    """Run run_agent with a reserved profile and a failing initial prompt."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    profiles = ProfileStore(tmp_path / "profiles")
    profiles.create("reviewer", "Review", "No edits")
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    backend = FakeBackend()
    monkeypatch.setattr(server, "PROFILE_STORE", profiles)
    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(
        server, "_effective_model_for_agent", AsyncMock(return_value="provider/model")
    )
    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", backend.request)
    monkeypatch.setattr(controller, "_refresh_children", AsyncMock(return_value=True))
    monkeypatch.setattr(controller, "_post_prompt", AsyncMock(side_effect=error))
    response = json.loads(
        await server.run_agent("Review", str(tmp_path), agent="mcp-reviewer", wait_s=0)
    )
    return controller, backend, profiles, response


@pytest.mark.asyncio
async def test_prompt_post_waits_for_slow_directory_boot() -> None:
    """The prompt POST outlasts OpenCode's per-directory service boot."""
    controller = OpenCodeController("opencode", "provider/model")
    request = AsyncMock(return_value=_reply("/prompt", {"data": {"id": "msg_1"}}))
    controller._request = request  # type: ignore[method-assign]
    await controller._post_prompt(SESSION, "task", "queue")
    assert request.await_args is not None
    assert request.await_args.kwargs["timeout"] == _PROMPT_TIMEOUT_S
    assert _PROMPT_TIMEOUT_S > 25


@pytest.mark.asyncio
async def test_prompt_timeout_keeps_run_alive_until_session_shows_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A timed-out POST may still be admitted; it must not be reported failed."""
    controller, backend, profiles, response = await _launch(
        monkeypatch, tmp_path, httpx.ReadTimeout("")
    )
    assert response["ok"] is True
    assert response["status"] == "running"
    assert "ReadTimeout" in response["warning"]
    assert any(
        event["type"] == "prompt.submission_uncertain"
        and event["data"]["error_type"] == "ReadTimeout"
        for event in response["activity"]
    )
    run = controller._runs[response["run_id"]]
    assert run.initial_prompt_unconfirmed == "ReadTimeout"
    assert profiles.list_uses("reviewer")

    # Still invisible, within the grace period: keep waiting, keep the lease.
    await controller._poll(run)
    assert run.phase == "running"
    assert run.warning is not None
    assert "initial prompt unconfirmed (ReadTimeout)" in run.warning

    # OpenCode finished booting the directory and admitted the prompt.
    backend.active = True
    backend.messages = [{"id": "msg_user", "type": "user", "time": {"created": 1}}]
    await controller._poll(run)
    assert run.initial_prompt_unconfirmed is None
    assert run.phase == "running"
    assert run.warning is None
    assert any(event["type"] == "prompt.admission_confirmed" for event in run.activity)

    backend.active = False
    backend.messages.append({"id": "msg_idle", "type": "idle", "time": {"created": 2}})
    await controller._poll(run)
    assert run.phase == "completed"
    await controller.drain_profile_releases()
    assert profiles.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_unconfirmed_prompt_fails_once_grace_passes_with_empty_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An idle session with no user message long after dispatch never got it."""
    controller, _backend, profiles, response = await _launch(
        monkeypatch, tmp_path, _status_error(502)
    )
    run = controller._runs[response["run_id"]]
    assert run.phase == "running"
    assert run.initial_prompt_unconfirmed == "HTTPStatusError: HTTP 502"

    run.created_at -= _INITIAL_PROMPT_ADMISSION_GRACE_S + 1
    await controller._poll(run)
    assert run.phase == "failed"
    assert run.initial_prompt_unconfirmed is None
    assert run.warning is None
    assert run.error is not None
    assert run.error.startswith("initial prompt not admitted;")
    assert "HTTP 502" in run.error

    # A later status check keeps the real reason instead of inventing one.
    await controller._poll(run)
    assert run.error.startswith("initial prompt not admitted;")
    await controller.drain_profile_releases()
    assert profiles.list_uses("reviewer") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError(""), "ConnectError"),
        (_status_error(400), "HTTPStatusError: HTTP 400"),
        (RuntimeError("opencode serve exited with code 1"), "RuntimeError"),
    ],
)
async def test_prompt_that_never_reached_opencode_fails_with_named_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: Exception,
    expected: str,
) -> None:
    """No connection, a rejection or no backend: the session has no task."""
    controller, _backend, profiles, response = await _launch(
        monkeypatch, tmp_path, error
    )
    assert response["ok"] is False
    assert response["status"] == "failed"
    assert response["error"].startswith("initial prompt not admitted;")
    assert expected in response["error"]
    run = controller._runs[response["run_id"]]
    assert run.initial_prompt_unconfirmed is None

    await controller._poll(run)
    assert run.phase == "failed"
    assert run.error == response["error"]
    await controller.drain_profile_releases()
    assert profiles.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_cancelled_launch_leaves_prompt_for_polling_to_settle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A caller that disconnects mid-dispatch cannot strand a running run."""
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    entered = asyncio.Event()

    async def hanging_prompt(session: str, text: str, delivery: str) -> dict[str, Any]:
        del session, text, delivery
        entered.set()
        await asyncio.Event().wait()
        return {}

    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", FakeBackend().request)
    monkeypatch.setattr(controller, "_post_prompt", hanging_prompt)
    launch = asyncio.create_task(controller.start("task", tmp_path, "plan", 0))
    await asyncio.wait_for(entered.wait(), timeout=1)
    launch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await launch
    [run] = controller._runs.values()
    assert run.phase == "running"
    assert run.initial_prompt_unconfirmed == "launch cancelled during dispatch"
    assert not run.busy

    restarted = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    restored = restarted._runs[run.run_id]
    assert restored.initial_prompt_unconfirmed == "launch cancelled during dispatch"


def test_reconciler_clears_saved_not_admitted_run(tmp_path: Path) -> None:
    """A crash between saving the failure and releasing it is recoverable."""
    profiles = ProfileStore(tmp_path / "profiles")
    profiles.create("reviewer", "Reviewer", "Read-only")
    db = RunStore(tmp_path / "saved" / "runs.sqlite3")
    lease = profiles.reserve_use("reviewer")
    assert lease is not None
    lease.bind("run_empty", SESSION, db.path)
    db.save(
        {
            "run_id": "run_empty",
            "session_id": SESSION,
            "agent": "mcp-reviewer",
            "phase": "failed",
            "error": "initial prompt not admitted; session ses_initial received "
            "no task: ConnectError",
            "pending_permissions": {},
        }
    )
    outcome = profiles.reconcile_uses("reviewer")
    assert len(outcome["cleared"]) == 1
    assert outcome["unresolved"] == []
    assert profiles.list_uses("reviewer") == []
