# pyright: reportPrivateUsage=false
"""Resuming a turn OpenCode gave up without recording that it ended."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

import controller as controller_module
from controller import OpenCodeController, RunState

if TYPE_CHECKING:
    from pathlib import Path

PROMPT = {"id": "msg_1", "type": "user", "time": {"created": 1000}, "text": "Go"}
WORKING: dict[str, Any] = {
    "id": "msg_2",
    "type": "assistant",
    "time": {"created": 2000},
    "content": [
        {
            "type": "tool",
            "id": "call_1",
            "name": "shell",
            "state": {"status": "running", "input": {}},
        }
    ],
}
IDLE = {"id": "msg_3", "type": "idle", "time": {"created": 3000}}


class Reply:
    """The part of an HTTP response the controller reads."""

    status_code = 200

    def __init__(self, data: object, **more: object) -> None:
        """Hold ``data`` as OpenCode wraps it."""
        self._body = {"data": data, **more}

    def json(self) -> object:
        """Return the decoded body."""
        return self._body


def _polled(
    tmp_path: Path,
    *,
    quiet_s: float = 90,
    active: bool = False,
    queued: bool = False,
    ended: bool = False,
) -> tuple[OpenCodeController, RunState, AsyncMock]:
    """A run whose turn began ``quiet_s`` ago, and what OpenCode says of it."""
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    run = RunState("run_d", "ses_d", tmp_path, "build")
    controller._runs[run.run_id] = run
    messages: list[dict[str, Any]] = [PROMPT, WORKING, *([IDLE] if ended else [])]

    async def request(method: str, url: str, **_: Any) -> Reply:  # noqa: ANN401
        assert method == "GET"
        if url == "/api/session/active":
            return Reply({run.session_id: {}} if active else {})
        if url.endswith("/message"):
            return Reply(list(reversed(messages)), cursor={})
        if url.endswith("/inbox"):
            return Reply([{"id": "in_1", "type": "user"}] if queued else [])
        if url == f"/api/session/{run.session_id}":
            return Reply({"id": run.session_id})
        return Reply([])

    controller._request = request  # type: ignore[assignment, method-assign]
    controller._owned_background_jobs = AsyncMock(return_value=())  # type: ignore[method-assign]
    controller._list_direct_children = AsyncMock(return_value=([], True))  # type: ignore[method-assign]
    send = AsyncMock(return_value={"ok": True})
    controller._message_serial = send  # type: ignore[method-assign]
    run.created_at -= quiet_s
    return controller, run, send


def _age(run: RunState, quiet_s: float) -> None:
    """Move everything the run has recorded into the past."""
    long_ago = time.time() - quiet_s
    run.last_progress_at = long_ago
    for item in run.activity:
        item["at"] = long_ago


@pytest.mark.asyncio
async def test_a_dropped_turn_is_resumed_after_a_minute(tmp_path: Path) -> None:
    """Even when it left a tool marked as running, and long before a stall."""
    controller, run, send = _polled(tmp_path)
    await controller._poll(run)
    assert controller_module._latest_tool_running(run.tool_states)
    assert run.phase == "running"
    send.assert_not_awaited()  # the first look counts as news

    _age(run, 90)
    await controller._poll(run)
    assert run.stall_task is not None
    await run.stall_task
    send.assert_awaited_once_with(
        run.run_id, controller_module._DROPPED_TURN_PROMPT, "interrupt"
    )
    recovering = next(a for a in run.activity if a["type"] == "stall.recovering")
    assert recovering["data"]["cause"] == "turn dropped by OpenCode"


@pytest.mark.asyncio
async def test_a_turn_dropped_a_third_time_is_flagged(tmp_path: Path) -> None:
    controller, run, send = _polled(tmp_path)
    run.stall_recoveries = controller_module._STALL_RECOVERY_LIMIT
    await controller._poll(run)
    _age(run, 90)
    await controller._poll(run)
    assert run.stall_task is not None
    await run.stall_task
    send.assert_not_awaited()
    assert run.stalled is True


@pytest.mark.parametrize(
    "other",
    [
        {"active": True},
        {"queued": True},
        {"ended": True},
        {"quiet_s": 30},
        {"unconfirmed": True},
        {"off": True},
    ],
    ids=lambda case: next(iter(case)),
)
@pytest.mark.asyncio
async def test_what_only_looks_like_a_dropped_turn_is_left_alone(
    tmp_path: Path, other: dict[str, Any]
) -> None:
    unconfirmed = other.pop("unconfirmed", False)
    off = other.pop("off", False)
    controller, run, send = _polled(tmp_path, **other)
    await controller._poll(run)
    _age(run, other.get("quiet_s", 90))
    if off:
        controller.stall_minutes = 0
    if unconfirmed:
        # The prompt's own admission check decides about these runs.
        run.initial_prompt_unconfirmed = "timed out"
        controller._list_messages = AsyncMock(return_value=[WORKING])  # type: ignore[method-assign]
    await controller._poll(run)
    if run.stall_task is not None:
        await run.stall_task
    send.assert_not_awaited()
    assert run.stall_recoveries == 0
