# pyright: reportPrivateUsage=false
"""Resuming runs whose provider stream went quiet, and retrying failed compactions."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import OpenCodeController, RunState

if TYPE_CHECKING:
    from pathlib import Path


def _quiet_run(tmp_path: Path, minutes: float = 30) -> RunState:
    run = RunState("run_s", "ses_s", tmp_path, "build")
    long_ago = time.time() - minutes * 60
    run.created_at = long_ago
    run.last_progress_at = long_ago
    run.activity = [{"seq": 1, "at": long_ago, "type": "tool", "data": {}}]
    return run


def _controller(tmp_path: Path) -> tuple[OpenCodeController, AsyncMock]:
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    send = AsyncMock(return_value={"ok": True})
    controller._message_serial = send  # type: ignore[method-assign]
    controller._owned_background_jobs = AsyncMock(return_value=())  # type: ignore[method-assign]
    return controller, send


@pytest.mark.asyncio
async def test_a_quiet_busy_run_is_interrupted_and_resumed(tmp_path: Path) -> None:
    """After the quiet period the run gets one interrupt-and-continue."""
    controller, send = _controller(tmp_path)
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run
    assert controller._check_stall(run, "frozen") is True
    assert run.stall_task is not None
    await run.stall_task
    send.assert_awaited_once_with(
        run.run_id, controller_module._STALL_PROMPT, "interrupt"
    )
    assert run.stall_recoveries == 1
    types = [item["type"] for item in run.activity]
    assert types[-2:] == ["stall.recovering", "stall.resumed"]
    # The recovery itself counts as activity: no second attempt straight away.
    assert controller._check_stall(run, "frozen") is False
    assert send.await_count == 1


@pytest.mark.parametrize(
    "busy_with",
    ["tool", "child", "permission", "jobs", "progress", "idle_session", "off"],
)
@pytest.mark.asyncio
async def test_work_in_progress_is_not_a_stall(tmp_path: Path, busy_with: str) -> None:
    """Executing tools, subagents, questions, jobs or reasoning keep it alone."""
    controller, send = _controller(tmp_path)
    run = _quiet_run(tmp_path)
    cause: Any = "frozen"
    if busy_with == "tool":
        run.tool_states = {"msg_1:a": "completed", "msg_2:b": "running"}
    elif busy_with == "child":
        run.active_children = {"ses_c"}
    elif busy_with == "permission":
        run.pending_permissions = {"per_1": {}}
    elif busy_with == "jobs":
        run.background_jobs_pending = 1
    elif busy_with == "progress":
        run.last_progress_at = time.time()
    elif busy_with == "idle_session":
        cause = None
    else:
        controller.stall_minutes = 0
    assert controller._check_stall(run, cause) is False
    assert run.stall_task is None
    send.assert_not_awaited()


def test_an_old_running_tool_does_not_mask_a_stall() -> None:
    """Only the newest message's tools count as executing."""
    assert controller_module._latest_tool_running({"msg_1:a": "running"}) is True
    assert (
        controller_module._latest_tool_running(
            {"msg_1:a": "running", "msg_2:b": "completed"}
        )
        is False
    )


@pytest.mark.asyncio
async def test_a_run_still_silent_after_two_recoveries_is_flagged(
    tmp_path: Path,
) -> None:
    """Recovery is bounded; then the run is flagged stalled instead."""
    controller, send = _controller(tmp_path)
    run = _quiet_run(tmp_path)
    run.stall_recoveries = 2
    controller._runs[run.run_id] = run
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    assert run.stalled is True
    send.assert_not_awaited()
    assert controller_module._run_flags(run) == ["stalled"]
    # Still quiet: the flag stays without another look.
    assert controller._check_stall(run, "frozen") is False
    assert run.stalled is True
    run.last_progress_at = time.time()
    assert controller._check_stall(run, "frozen") is True
    assert run.stalled is False


@pytest.mark.asyncio
async def test_a_used_up_run_with_background_work_is_not_flagged(
    tmp_path: Path,
) -> None:
    """Background jobs, which active polls do not list, defer the flag."""
    controller, send = _controller(tmp_path)
    job = controller_module._BackgroundJob("job_1", "ses_s", "running", "sh_1")
    controller._owned_background_jobs = AsyncMock(return_value=(job,))  # type: ignore[method-assign]
    run = _quiet_run(tmp_path)
    run.stall_recoveries = 2
    controller._runs[run.run_id] = run
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    assert run.stalled is False
    assert run.activity[-1]["type"] == "stall.flag_deferred"
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_turning_recovery_off_stops_a_resend_in_progress(
    tmp_path: Path,
) -> None:
    """stall_minutes=0 set during the job lookup stops the resend."""
    controller, send = _controller(tmp_path)
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run

    async def lookup(_: RunState) -> tuple[object, ...]:
        controller.stall_minutes = 0
        return ()

    controller._owned_background_jobs = lookup  # type: ignore[method-assign,assignment]
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    send.assert_not_awaited()
    assert run.stall_recoveries == 0


def test_progress_signature_sees_reasoning_grow() -> None:
    """Reasoning text growing in the newest message is progress."""
    first: list[dict[str, Any]] = [
        {
            "id": "msg_1",
            "type": "assistant",
            "content": [{"type": "reasoning", "text": "a"}],
        }
    ]
    later: list[dict[str, Any]] = [
        {
            "id": "msg_1",
            "type": "assistant",
            "content": [{"type": "reasoning", "text": "ab"}],
        }
    ]
    sign = controller_module._progress_signature
    assert sign(first) != sign(later)


def test_failed_compactions_are_retried() -> None:
    """compaction.failed is treated like a passing provider error."""
    failure = controller_module._TurnError(
        {
            "type": "compaction.failed",
            "message": "Compaction summary did not match the required template",
        },
        "msg_1",
        None,
    )
    assert failure.transient is True
    assert failure.rate_limited is False


@pytest.mark.asyncio
async def test_the_stall_setting_is_validated_and_saved(tmp_path: Path) -> None:
    """0 to 240 minutes; saved across restarts."""
    controller, _ = _controller(tmp_path)
    assert controller.stall_minutes == 15
    assert (await controller.set_stall_minutes(0))["ok"] is True
    assert (await controller.set_stall_minutes(241))["ok"] is False
    assert (await controller.set_stall_minutes("5"))["ok"] is False
    restarted, _ = _controller(tmp_path)
    assert restarted.stall_minutes == 0
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_recovery_is_skipped_when_the_run_moved_on(tmp_path: Path) -> None:
    """Progress or a cancel between the check and the send cancels the resend."""
    controller, send = _controller(tmp_path)
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run
    assert controller._check_stall(run, "frozen") is True
    run.progress_signature = ("moved",)
    assert run.stall_task is not None
    await run.stall_task
    send.assert_not_awaited()
    assert run.stall_recoveries == 0
    assert run.activity[-1]["type"] == "stall.recovery_skipped"


@pytest.mark.asyncio
async def test_a_refused_recovery_is_not_counted(tmp_path: Path) -> None:
    """Only resends that went out use up the two recoveries."""
    controller, send = _controller(tmp_path)
    send.return_value = {"ok": False, "error": "model is being switched"}
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    assert run.stall_recoveries == 0
    assert run.activity[-1]["type"] == "stall.recovery_failed"


def test_a_compaction_in_progress_is_work() -> None:
    """A running compaction among the newest messages is not a stall."""
    busy: list[dict[str, Any]] = [{"type": "compaction", "status": "running"}]
    done: list[dict[str, Any]] = [{"type": "compaction", "status": "completed"}]
    assert controller_module._compacting(busy) is True
    assert controller_module._compacting(done) is False


@pytest.mark.asyncio
async def test_a_finished_job_does_not_prevent_a_recovery(tmp_path: Path) -> None:
    """Its result waits for the frozen turn, so it would stay for ever."""
    controller, send = _controller(tmp_path)
    job = controller_module._BackgroundJob("job_1", "ses_s", "completed", "sh_1")
    controller._owned_background_jobs = AsyncMock(return_value=(job,))  # type: ignore[method-assign]
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_background_job_found_before_the_resend_stops_it(
    tmp_path: Path,
) -> None:
    """Active polls do not list jobs, so the recovery checks them itself."""
    controller, send = _controller(tmp_path)
    controller._owned_background_jobs = AsyncMock(return_value=None)  # type: ignore[method-assign]
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    send.assert_not_awaited()
    assert run.activity[-1]["type"] == "stall.recovery_skipped"


@pytest.mark.asyncio
async def test_an_uncertain_resend_still_counts(tmp_path: Path) -> None:
    """If the interrupt or prompt may have gone out, the attempt is used."""
    controller, send = _controller(tmp_path)
    send.side_effect = RuntimeError("response lost")
    run = _quiet_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    assert run.stall_recoveries == 1
    assert run.activity[-1]["data"]["refunded"] is False


@pytest.mark.parametrize("found", ["child", "progress"])
@pytest.mark.asyncio
async def test_work_found_during_the_lookup_prevents_the_flag(
    tmp_path: Path, found: str
) -> None:
    """A poll that finds work while jobs are listed is not overruled."""
    controller, _ = _controller(tmp_path)
    run = _quiet_run(tmp_path)
    run.stall_recoveries = 2
    controller._runs[run.run_id] = run

    async def lookup(_: RunState) -> tuple[object, ...]:
        if found == "child":
            run.active_children = {"ses_c"}
        else:
            run.last_progress_at = time.time()
        return ()

    controller._owned_background_jobs = lookup  # type: ignore[method-assign,assignment]
    controller._check_stall(run, "frozen")
    assert run.stall_task is not None
    await run.stall_task
    assert run.stalled is False
