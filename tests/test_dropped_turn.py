# pyright: reportPrivateUsage=false
"""Runs OpenCode is not working on, though nothing says that they ended."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import OpenCodeController, RunState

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


def _job(status: str, kind: str = "shell") -> dict[str, Any]:
    return {
        "id": "job_1",
        "sessionID": "ses_d",
        "kind": kind,
        "status": status,
        **({"shellID": "sh_1"} if kind == "shell" else {}),
    }


class OpenCode:
    """What OpenCode says of one run; each part can change between polls."""

    def __init__(self, **state: Any) -> None:  # noqa: ANN401
        """Start with a turn that began, and that nothing runs any more."""
        self.active: set[str] = state.get("active", set())
        self.queued: bool = state.get("queued", False)
        self.ended: bool = state.get("ended", False)
        self.jobs: list[dict[str, Any]] = state.get("jobs", [])
        self.children: list[dict[str, Any]] = state.get("children", [])

    async def request(self, method: str, url: str, **_: Any) -> Reply:  # noqa: ANN401
        """Answer the requests that polling makes."""
        assert method == "GET"
        if url == "/api/session/active":
            return Reply(dict.fromkeys(self.active))
        if url == controller_module._BACKGROUND_JOB_PATH:
            return Reply(self.jobs)
        if url.endswith("/message"):
            messages = [PROMPT, WORKING, *([IDLE] if self.ended else [])]
            return Reply(list(reversed(messages)), cursor={})
        if url.endswith("/inbox"):
            return Reply([{"id": "in_1", "type": "user"}] if self.queued else [])
        if url == "/api/session/ses_d":
            return Reply({"id": "ses_d"})
        return Reply([])


def _polled(
    tmp_path: Path, opencode: OpenCode
) -> tuple[OpenCodeController, RunState, AsyncMock]:
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    run = RunState("run_d", "ses_d", tmp_path, "build")
    controller._runs[run.run_id] = run
    controller._request = opencode.request  # type: ignore[assignment, method-assign]

    async def children(parent: str) -> tuple[list[dict[str, Any]], bool]:
        return (opencode.children if parent == run.session_id else []), True

    controller._list_direct_children = children  # type: ignore[assignment, method-assign]
    send = AsyncMock(return_value={"ok": True})
    controller._message_serial = send  # type: ignore[method-assign]
    return controller, run, send


def _age(run: RunState, quiet_s: float) -> None:
    """Move everything the run has recorded, and what it looks like, back."""
    long_ago = time.time() - quiet_s
    run.created_at = run.last_progress_at = long_ago
    run.child_refresh_at = 0.0
    for item in run.activity:
        item["at"] = long_ago
    if run.quiet_cause is not None:
        run.quiet_cause = (run.quiet_cause[0], time.monotonic() - quiet_s)


async def _poll_twice(
    controller: OpenCodeController, run: RunState, quiet_s: float
) -> None:
    """Poll, let ``quiet_s`` pass without news, and poll again."""
    await controller._poll(run)
    _age(run, quiet_s)
    await controller._poll(run)
    if run.stall_task is not None:
        await run.stall_task


CHILD = {"id": "ses_c", "parentID": "ses_d", "time": {"busy": 5000}}


@pytest.mark.parametrize(
    "left_behind",
    [
        {},
        {"children": [CHILD]},
        {"jobs": [_job("completed")]},
        {"jobs": [_job("running", "subagent")]},
        {"jobs": [_job("running")]},
    ],
    ids=["tool", "subagent", "due-result", "subagent-job", "shell-job"],
)
@pytest.mark.asyncio
async def test_a_dropped_turn_is_resumed_after_a_minute(
    tmp_path: Path, left_behind: dict[str, Any]
) -> None:
    """Whatever it left behind that still looks busy, and without an interrupt."""
    controller, run, send = _polled(tmp_path, OpenCode(**left_behind))
    await _poll_twice(controller, run, 90)
    assert controller_module._latest_tool_running(run.tool_states)
    send.assert_awaited_once_with(
        run.run_id, controller_module._DROPPED_TURN_PROMPT, "steer"
    )
    recovering = next(a for a in run.activity if a["type"] == "stall.recovering")
    assert recovering["data"]["cause"] == "dropped"
    assert run.stall_recoveries == 1


@pytest.mark.asyncio
async def test_one_look_is_not_enough(tmp_path: Path) -> None:
    """A long tool call is quiet too, and OpenCode may only be restarting."""
    opencode = OpenCode(active={"ses_d"})
    controller, run, send = _polled(tmp_path, opencode)
    await controller._poll(run)
    _age(run, 600)
    opencode.active = set()
    await controller._poll(run)
    opencode.active = {"ses_d"}
    await controller._poll(run)
    opencode.active = set()
    await controller._poll(run)
    assert run.stall_recoveries == 0
    send.assert_not_awaited()

    _age(run, 90)
    await controller._poll(run)
    assert run.stall_task is not None
    await run.stall_task
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_turn_dropped_a_third_time_is_flagged(tmp_path: Path) -> None:
    controller, run, send = _polled(tmp_path, OpenCode(jobs=[_job("completed")]))
    run.stall_recoveries = controller_module._STALL_RECOVERY_LIMIT
    await _poll_twice(controller, run, 90)
    send.assert_not_awaited()
    assert run.stalled is True


@pytest.mark.parametrize(
    "state",
    [
        {"queued": True},
        {"queued": True, "ended": True},
        {"ended": True, "jobs": [_job("completed")]},
        {"ended": True, "jobs": [_job("running", "subagent")]},
    ],
    ids=["prompt", "next-prompt", "due-result", "subagent-job"],
)
@pytest.mark.asyncio
async def test_work_that_nothing_takes_up_is_flagged(
    tmp_path: Path, state: dict[str, Any]
) -> None:
    """Another prompt would only join it, so the caller gets to know instead."""
    opencode = OpenCode(**state)
    controller, run, send = _polled(tmp_path, opencode)
    await _poll_twice(controller, run, 90)
    assert run.phase == "running"
    assert run.stalled is False
    await _poll_twice(controller, run, controller.stall_minutes * 60 + 1)
    assert run.stalled is True
    send.assert_not_awaited()

    opencode.active = {"ses_d"}
    await controller._poll(run)
    assert run.stalled is False


@pytest.mark.parametrize(
    "state",
    [
        {"active": {"ses_d"}},
        {"active": {"ses_c"}, "children": [CHILD]},
        {"ended": True},
        {"ended": True, "jobs": [_job("running")]},
    ],
    ids=["busy", "busy-subagent", "finished", "shell-job"],
)
@pytest.mark.asyncio
async def test_a_healthy_run_is_left_alone(
    tmp_path: Path, state: dict[str, Any]
) -> None:
    """Even after hours, as a tool, a subagent or a shell command may take."""
    controller, run, send = _polled(tmp_path, OpenCode(**state))
    await _poll_twice(controller, run, 9000)
    send.assert_not_awaited()
    assert run.stalled is False
    assert run.stall_recoveries == 0


@pytest.mark.parametrize("why", ["too-soon", "unconfirmed", "off", "cancelled"])
@pytest.mark.asyncio
async def test_a_dropped_turn_is_not_always_resumed(tmp_path: Path, why: str) -> None:
    controller, run, send = _polled(tmp_path, OpenCode())
    await controller._poll(run)
    _age(run, 30 if why == "too-soon" else 90)
    if why == "off":
        controller.stall_minutes = 0
    elif why == "cancelled":
        run.cancel_requested = True
    elif why == "unconfirmed":
        # The prompt's own admission check decides about these runs.
        run.initial_prompt_unconfirmed = "timed out"
        controller._list_messages = AsyncMock(return_value=[WORKING])  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.stall_task is None
    send.assert_not_awaited()
    assert run.stalled is False
