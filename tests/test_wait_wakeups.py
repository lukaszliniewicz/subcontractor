# pyright: reportPrivateUsage=false
"""wait_agent holds for its budget unless the caller can see something new."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import OpenCodeController, RunState

if TYPE_CHECKING:
    from pathlib import Path


def _running(tmp_path: Path) -> tuple[OpenCodeController, RunState]:
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_wait", "ses_wait", tmp_path, "build", phase="running")
    controller._runs[run.run_id] = run
    return controller, run


@pytest.mark.asyncio
async def test_internal_bookkeeping_does_not_end_wait_early(tmp_path: Path) -> None:
    """Notifications with no visible change keep the caller waiting."""
    controller, run = _running(tmp_path)
    polls = 0

    async def poll(target: RunState, budget: float) -> bool:
        nonlocal polls
        del budget
        polls += 1
        # E.g. a newly seen user echo: persisted and notified, nothing to show.
        target.seen_message_ids.add(f"msg_{polls}")
        controller._notify(target)
        return True

    controller._bounded_poll = poll  # type: ignore[method-assign]
    loop = asyncio.get_running_loop()
    started = loop.time()
    snapshot = await controller.wait(run.run_id, wait_seconds=1.2, cursor=0)
    assert loop.time() - started >= 1.1
    assert polls >= 2
    assert snapshot["status"] == "running"
    assert snapshot["activity"] == []


@pytest.mark.asyncio
async def test_new_activity_still_returns_promptly(tmp_path: Path) -> None:
    """Visible progress ends the wait without using the whole budget."""
    controller, run = _running(tmp_path)
    polls = 0

    async def poll(target: RunState, budget: float) -> bool:
        nonlocal polls
        del budget
        polls += 1
        if polls == 2:
            controller._record(target, "message.assistant", {"text": "progress"})
        controller._notify(target)
        return True

    controller._bounded_poll = poll  # type: ignore[method-assign]
    loop = asyncio.get_running_loop()
    started = loop.time()
    snapshot = await controller.wait(run.run_id, wait_seconds=10, cursor=0)
    assert loop.time() - started < 3
    assert [item["type"] for item in snapshot["activity"]] == ["message.assistant"]


@pytest.mark.asyncio
async def test_concurrent_visible_change_wakes_waiter(tmp_path: Path) -> None:
    """A change made by another task (e.g. a warning) is reported at once."""
    controller, run = _running(tmp_path)

    async def poll(target: RunState, budget: float) -> bool:
        del target, budget
        return True

    controller._bounded_poll = poll  # type: ignore[method-assign]

    async def warn_soon() -> None:
        await asyncio.sleep(0.2)
        run.warning = "session inbox unavailable"
        controller._notify(run)

    loop = asyncio.get_running_loop()
    started = loop.time()
    task = asyncio.create_task(warn_soon())
    snapshot = await controller.wait(run.run_id, wait_seconds=10, cursor=0)
    await task
    assert loop.time() - started < 1
    assert snapshot["warning"] == "session inbox unavailable"


@pytest.mark.asyncio
async def test_attention_waiters_ignore_progress_and_share_the_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two clients get actionable state and their own cursors without extra polls."""
    controller, run = _running(tmp_path)

    async def stand_in_monitor() -> None:
        await asyncio.Event().wait()

    async def unexpected_poll(_run: RunState, _budget: float) -> bool:
        pytest.fail("a monitored attention wait must not initiate a backend poll")

    controller._monitor_task = asyncio.create_task(stand_in_monitor())
    monkeypatch.setattr(controller, "_bounded_poll", unexpected_poll)
    controller._record(run, "message.assistant", {"text": "first"})
    waiters = [
        asyncio.create_task(
            controller.wait(
                run.run_id, wait_seconds=5, until="attention", cursor=cursor
            )
        )
        for cursor in (0, 1)
    ]
    try:
        await asyncio.sleep(0)
        controller._record(run, "message.assistant", {"text": "progress"})
        controller._notify(run)
        await asyncio.sleep(0)
        assert all(not task.done() for task in waiters)

        run.phase = "needs_permission"
        controller._notify(run)
        first, second = await asyncio.wait_for(asyncio.gather(*waiters), timeout=1)
        assert first["status"] == second["status"] == "needs_permission"
        assert first["wait_reason"] == second["wait_reason"] == "attention"
        assert len(first["activity"]) == 2
        assert len(second["activity"]) == 1
        assert first["cursor"] == second["cursor"] == 2
    finally:
        for task in waiters:
            task.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        await controller.close()


@pytest.mark.asyncio
async def test_attention_mode_waits_for_deadline_after_a_slow_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow backend refresh is not an actionable event or an early timeout."""
    controller, run = _running(tmp_path)
    monkeypatch.setattr(controller_module, "_ATTENTION_FALLBACK_POLL_S", 1)
    polls = 0

    async def slow_refresh(_run: RunState, _budget: float) -> bool:
        nonlocal polls
        polls += 1
        return False

    monkeypatch.setattr(controller, "_bounded_poll", slow_refresh)
    loop = asyncio.get_running_loop()
    started = loop.time()
    first, second = await asyncio.gather(
        controller.wait(run.run_id, wait_seconds=0.05, until="attention"),
        controller.wait(run.run_id, wait_seconds=0.05, until="attention"),
    )
    assert loop.time() - started >= 0.045
    assert first["status"] == second["status"] == "running"
    assert first["wait_reason"] == second["wait_reason"] == "deadline"
    assert "warning" not in first
    assert polls == 1


@pytest.mark.asyncio
async def test_attention_wait_returns_cleanly_on_service_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, run = _running(tmp_path)

    entered = asyncio.Event()

    async def refresh(_run: RunState) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(controller, "_poll_serial", refresh)
    pending = asyncio.create_task(
        controller.wait(run.run_id, wait_seconds=30, until="attention")
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    await controller.close()
    result = await asyncio.wait_for(pending, timeout=1)
    assert result["status"] == "running"
    assert result["wait_reason"] == "service_closing"


@pytest.mark.asyncio
async def test_activity_wait_returns_as_soon_as_the_service_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, run = _running(tmp_path)
    entered = asyncio.Event()

    async def refresh(_run: RunState, _budget: float) -> bool:
        assert not entered.is_set(), "a closing service must not ask OpenCode again"
        _run.last_poll_at = asyncio.get_running_loop().time()
        entered.set()
        return True

    monkeypatch.setattr(controller, "_bounded_poll", refresh)
    pending = asyncio.create_task(controller.wait(run.run_id, wait_seconds=30))
    await asyncio.wait_for(entered.wait(), timeout=1)
    controller.begin_closing()
    result = await asyncio.wait_for(pending, timeout=1)
    assert result["status"] == "running"
    await controller.close()
