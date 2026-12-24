# pyright: reportPrivateUsage=false
"""Safe, opt-out time-based retention of old MCP run records."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, cast

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunPhase, RunState
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _idle_native_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local-retention tests use an idle backend with no descendants or jobs."""

    async def request(
        _controller: OpenCodeController, method: str, path: str, **_kwargs: object
    ) -> httpx.Response:
        assert method == "GET"
        assert path in {"/api/session", "/api/experimental/job"}
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(OpenCodeController, "_request", request)


def _mark_old(db: Path, run_id: str, *, days: int = 8) -> None:
    """Age only a disposable test database's last-update timestamp."""
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE runs SET updated_at = datetime('now', ?) WHERE run_id = ?",
            (f"-{days} days", run_id),
        )


@pytest.mark.asyncio
async def test_pruning_culls_only_old_inactive_runs_and_indexes(tmp_path: Path) -> None:
    """Never delete live or unconfirmed work, even when its DB row is ancient."""
    db = tmp_path / "state" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=False,
    )
    phases = {
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
        "interrupted": "interrupted",
        "running": "running",
        "needs_permission": "needs_permission",
        "unconfirmed": "cancel_unconfirmed",
    }
    for name, phase in phases.items():
        run = RunState(
            f"run_{name}",
            f"ses_{name}",
            tmp_path,
            "plan",
            phase=cast("RunPhase", phase),
            child_sessions={f"child_{name}"},
        )
        controller._runs[run.run_id] = run
        controller._session_to_run[run.session_id] = run.run_id
        controller._session_to_run[f"child_{name}"] = run.run_id
        controller._persist(run)
        _mark_old(db, run.run_id)

    assert await controller.prune_expired_runs() == 4
    assert {item["run_id"] for item in controller.list_runs()} == {
        "run_running",
        "run_needs_permission",
        "run_unconfirmed",
    }
    assert {item["run_id"] for item in RunStore(db).load_all()} == {
        "run_running",
        "run_needs_permission",
        "run_unconfirmed",
    }
    assert "ses_completed" not in controller._session_to_run
    assert "child_cancelled" not in controller._session_to_run


@pytest.mark.asyncio
async def test_pruning_disabled_or_recent_records_are_retained(tmp_path: Path) -> None:
    """Opt out with zero; retain recent terminal records even when enabled."""
    db = tmp_path / "disabled" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=0,
        prune_opencode=False,
    )
    run = RunState("run_old", "ses_old", tmp_path, "plan", phase="completed")
    controller._runs[run.run_id] = run
    controller._persist(run)
    _mark_old(db, run.run_id, days=90)
    assert await controller.prune_expired_runs() == 0
    assert "run_old" in controller._runs
    controller.retention_days = 7
    fresh = RunState("run_new", "ses_new", tmp_path, "plan", phase="completed")
    controller._runs[fresh.run_id] = fresh
    controller._persist(fresh)
    assert await controller.prune_expired_runs() == 1
    assert "run_new" in controller._runs


@pytest.mark.asyncio
async def test_incomplete_or_blocked_runs_cannot_be_pruned(tmp_path: Path) -> None:
    """Pending permissions and in-flight controls always protect old runs."""
    db = tmp_path / "guards" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=False,
    )
    blocked = RunState(
        "run_blocked",
        "ses_blocked",
        tmp_path,
        "plan",
        phase="interrupted",
        pending_permissions={"p1": {"id": "p1"}},
    )
    busy = RunState(
        "run_busy",
        "ses_busy",
        tmp_path,
        "plan",
        phase="completed",
        inflight_controls=1,
    )
    uncertain = RunState(
        "run_uncertain",
        "ses_uncertain",
        tmp_path,
        "plan",
        phase="interrupted",
        cancel_requested=True,
    )
    polling = RunState(
        "run_polling", "ses_polling", tmp_path, "plan", phase="completed"
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def held_poll() -> None:
        entered.set()
        await release.wait()

    polling.poll_task = asyncio.create_task(held_poll())
    await entered.wait()
    try:
        for run in (blocked, busy, uncertain, polling):
            controller._runs[run.run_id] = run
            controller._persist(run)
            _mark_old(db, run.run_id)
        assert await controller.prune_expired_runs() == 0
        assert len(controller.list_runs()) == 4
    finally:
        release.set()
        await polling.poll_task


@pytest.mark.asyncio
async def test_automatic_pruning_runs_after_service_monitor_starts(
    tmp_path: Path,
) -> None:
    """A server lifecycle starts cleanup without any client asking for it."""
    db = tmp_path / "periodic" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        monitor_interval_s=0.02,
        prune_opencode=False,
    )
    run = RunState("run_expired", "ses_expired", tmp_path, "plan", phase="completed")
    controller._runs[run.run_id] = run
    controller._persist(run)
    _mark_old(db, run.run_id)
    controller.start_monitoring()
    try:
        async with asyncio.timeout(1.0):
            while "run_expired" in controller._runs:  # noqa: ASYNC110 - external lifecycle task
                await asyncio.sleep(0.01)
        assert RunStore(db).load_all() == []
    finally:
        await controller.close()


@pytest.mark.parametrize("bad_retention", [-1, float("inf"), float("nan")])
def test_invalid_retention_days_is_rejected(
    tmp_path: Path, bad_retention: float
) -> None:
    """Reject values that would lead to accidental mass deletion."""
    with pytest.raises(ValueError, match="retention"):
        OpenCodeController(
            "opencode",
            "provider/model",
            state_path=tmp_path / "bad" / "runs.sqlite3",
            retention_days=bad_retention,
        )


@pytest.mark.asyncio
async def test_confirmed_cancel_with_intent_is_prunable(tmp_path: Path) -> None:
    """A successful cancellation usually retains intent but is safely terminal."""
    db = tmp_path / "cancelled" / "runs.sqlite3"
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=False,
    )
    run = RunState(
        "run_confirmed",
        "ses_confirmed",
        tmp_path,
        "plan",
        phase="cancelled",
        cancel_requested=True,
    )
    c._runs[run.run_id] = run
    c._persist(run)
    _mark_old(db, run.run_id)
    assert await c.prune_expired_runs() == 1
    assert RunStore(db).load_all() == []


@pytest.mark.asyncio
async def test_dry_run_keeps_both_databases_untouched(tmp_path: Path) -> None:
    """Previewing retention never deletes any MCP or OpenCode information."""
    db = tmp_path / "dryrun" / "runs.sqlite3"
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_dry_run=True,
    )
    run = RunState("run_preview", "ses_preview", tmp_path, "plan", phase="completed")
    c._runs[run.run_id] = run
    c._persist(run)
    _mark_old(db, run.run_id)
    assert await c.prune_expired_runs() == 0
    assert RunStore(db).load_all()[0]["run_id"] == "run_preview"
    assert c.prune_opencode is True


@pytest.mark.asyncio
async def test_old_unprunable_rows_do_not_starve_younger_expired_runs(
    tmp_path: Path,
) -> None:
    """Rotate limited batches even when the first twenty runs are protected."""
    db = tmp_path / "rotation" / "runs.sqlite3"
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=False,
    )
    for index in range(20):
        run = RunState(
            f"run_blocked_{index:02d}",
            f"ses_blocked_{index}",
            tmp_path,
            "plan",
            phase="interrupted",
            pending_permissions={"perm": {"sessionID": f"ses_blocked_{index}"}},
        )
        c._runs[run.run_id] = run
        c._persist(run)
        _mark_old(db, run.run_id, days=12)
    eligible = RunState(
        "run_later",
        "ses_later",
        tmp_path,
        "plan",
        phase="completed",
    )
    c._runs[eligible.run_id] = eligible
    c._persist(eligible)
    _mark_old(db, eligible.run_id, days=8)

    assert await c.prune_expired_runs() == 0
    assert await c.prune_expired_runs() == 1
    assert "run_later" not in c._runs
    assert len(RunStore(db).load_all()) == 20


@pytest.mark.asyncio
async def test_slow_native_cleanup_does_not_block_liveness_monitor(
    tmp_path: Path,
) -> None:
    """Expensive native deletion cannot prevent newly finished runs from settling."""
    db = tmp_path / "independent" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        monitor_interval_s=0.02,
        prune_opencode=True,
    )
    old = RunState(
        "run_expired",
        "ses_expired",
        tmp_path,
        "plan",
        phase="completed",
    )
    active = RunState("run_active", "ses_active", tmp_path, "plan")
    controller._runs.update({old.run_id: old, active.run_id: active})
    controller._persist(old)
    controller._persist(active)
    _mark_old(db, old.run_id)
    pruning_entered = asyncio.Event()
    release_pruning = asyncio.Event()

    async def slow_pruning(run: RunState) -> bool:
        assert run.run_id == old.run_id
        pruning_entered.set()
        await release_pruning.wait()
        return True

    async def completed_poll(run: RunState) -> None:
        assert run.run_id == active.run_id
        run.phase = "completed"
        controller._notify(run)

    controller._prune_opencode_run = slow_pruning  # type: ignore[method-assign]
    controller._poll = completed_poll  # type: ignore[method-assign]
    controller.start_monitoring()
    try:
        await asyncio.wait_for(pruning_entered.wait(), timeout=1.5)
        async with asyncio.timeout(1.5):
            while active.phase != "completed":  # noqa: ASYNC110 - test external task
                await asyncio.sleep(0.01)
        assert old.pruning is True
        assert active.phase == "completed"
        assert (
            next(
                item
                for item in RunStore(db).load_all()
                if item["run_id"] == active.run_id
            )["phase"]
            == "completed"
        )
    finally:
        release_pruning.set()
        await controller.close()


@pytest.mark.asyncio
async def test_shrinking_sqlite_result_set_does_not_delay_next_cleanup_batch(
    tmp_path: Path,
) -> None:
    """Offset reset happens in the same sweep after deleting the first 20."""
    db = tmp_path / "shrinking" / "runs.sqlite3"
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=False,
    )
    for index in range(30):
        run = RunState(
            f"run_{index:03d}",
            f"ses_{index:03d}",
            tmp_path,
            "plan",
            phase="completed",
        )
        c._runs[run.run_id] = run
        c._persist(run)
        _mark_old(db, run.run_id)
    assert await c.prune_expired_runs() == 20
    assert await c.prune_expired_runs() == 10
    assert RunStore(db).load_all() == []


@pytest.mark.asyncio
async def test_restarting_monitor_does_not_orphan_first_cleanup_task(
    tmp_path: Path,
) -> None:
    """Failed/restarted monitoring must not create a second retention worker."""
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=tmp_path / "restart" / "runs.db",
        retention_days=7,
        monitor_interval_s=0.02,
        prune_opencode=False,
    )
    c.start_monitoring()
    original_pruner = c._prune_task
    first_monitor = c._monitor_task
    assert original_pruner is not None
    assert first_monitor is not None
    first_monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_monitor
    await asyncio.sleep(0)
    c.start_monitoring()
    try:
        assert c._prune_task is original_pruner
        assert c._monitor_task is not first_monitor
    finally:
        await c.close()
    assert original_pruner.done()
