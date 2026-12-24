# pyright: reportPrivateUsage=false
"""Regressions for autonomous run liveness and durable restart reconciliation."""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path


class Reply:
    """A minimal OpenCode JSON response."""

    def __init__(self, value: object) -> None:
        """Retain a decoded OpenCode payload."""
        self.value = value

    def json(self) -> object:
        """Return the decoded payload."""
        return self.value


def _saved_run(
    tmp_path: Path, *, run_id: str = "run_orphan", phase: str = "running"
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "session_id": f"ses_{run_id}",
        "directory": str(tmp_path),
        "agent": "plan",
        "created_at": 100.0,
        "phase": phase,
        "result": "Recovered output",
    }


def test_restore_persists_interrupted_phase_without_any_poll(tmp_path: Path) -> None:
    """A restored stale run must never leave its SQLite row saying running."""
    db = tmp_path / "runs" / "runs.sqlite3"
    store = RunStore(db)
    store.save(_saved_run(tmp_path))
    first = OpenCodeController("opencode", "provider/model", state_path=db)
    assert first.get("run_orphan")["status"] == "interrupted"
    assert (
        next(r for r in store.load_all() if r["run_id"] == "run_orphan")["phase"]
        == "interrupted"
    )
    assert first.get_output("run_orphan")["output_text"] == "Recovered output"
    second = OpenCodeController("opencode", "provider/model", state_path=db)
    assert second.get("run_orphan")["status"] == "interrupted"
    assert (
        next(r for r in store.load_all() if r["run_id"] == "run_orphan")["phase"]
        == "interrupted"
    )


@pytest.mark.asyncio
async def test_background_monitor_finishes_unpolled_run_and_persists(
    tmp_path: Path,
) -> None:
    """Session completion becomes durable even when no client polls the run."""
    db = tmp_path / "state" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        monitor_interval_s=0.02,
    )
    run = RunState("run_unwatched", "ses_unwatched", tmp_path, "plan")
    controller._runs[run.run_id] = run
    controller._session_to_run[run.session_id] = run.run_id
    controller._notify(run)
    finished = asyncio.Event()

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply(
                {
                    "data": {}
                    if finished.is_set()
                    else {"ses_unwatched": {"type": "running"}}
                }
            )
        if path == "/api/session/ses_unwatched":
            return Reply(
                {"data": {"outcome": "succeeded" if finished.is_set() else None}}
            )
        if path == "/api/session":
            return Reply({"data": [], "cursor": {"next": None}})
        if path.endswith("/message"):
            return Reply(
                {
                    "data": [{"id": "msg_idle", "type": "idle", "outcome": "succeeded"}]
                    if finished.is_set()
                    else [],
                    "cursor": {"next": None},
                }
            )
        return Reply({"data": []})

    controller._request = backend  # type: ignore[method-assign]
    controller.start_monitoring()
    try:
        finished.set()
        async with asyncio.timeout(1.5):
            while run.phase != "completed":  # noqa: ASYNC110 - external monitor updates state
                await asyncio.sleep(0.01)
        assert (
            next(r for r in RunStore(db).load_all() if r["run_id"] == run.run_id)[
                "phase"
            ]
            == "completed"
        )
    finally:
        await controller.close()


@pytest.mark.asyncio
async def test_monitor_preserves_running_on_transient_backend_failure(
    tmp_path: Path,
) -> None:
    """The watcher cannot declare success when status is temporarily unavailable."""
    controller = OpenCodeController(
        "opencode", "provider/model", monitor_interval_s=0.02
    )
    run = RunState("run_transient", "ses_transient", tmp_path, "plan")
    controller._runs[run.run_id] = run
    polls = 0

    async def intermittent(run: RunState) -> None:
        del run
        nonlocal polls
        polls += 1
        if polls < 3:
            message = "backend disconnected"
            raise RuntimeError(message)
        run_ref = controller._runs["run_transient"]
        run_ref.phase = "completed"
        controller._notify(run_ref)

    controller._poll = intermittent  # type: ignore[method-assign]
    controller.start_monitoring()
    try:
        async with asyncio.timeout(1.5):
            while run.phase != "completed":  # noqa: ASYNC110 - external monitor updates state
                await asyncio.sleep(0.01)
        assert polls >= 3
    finally:
        await controller.close()


@pytest.mark.asyncio
async def test_mcp_lifespan_starts_and_stops_monitor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Monitoring must be tied to service lifetime, not to a particular call."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    server = importlib.import_module("subcontractor.server")
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=tmp_path / "service" / "runs.db",
        monitor_interval_s=0.02,
    )
    monkeypatch.setattr(server, "controller", controller)
    app = server.mcp.streamable_http_app(
        stateless_http=True, json_response=True, host="testserver"
    )
    async with app.router.lifespan_context(app):
        assert controller.monitoring is True
    assert controller.monitoring is False


@pytest.mark.asyncio
async def test_monitor_leaves_unconfirmed_cancellations_untouched(
    tmp_path: Path,
) -> None:
    """Uncertain cancellations are not silently retried by the liveness sweep."""
    controller = OpenCodeController(
        "opencode", "provider/model", monitor_interval_s=0.02
    )
    run = RunState(
        "run_uncertain",
        "ses_uncertain",
        tmp_path,
        "plan",
        phase="cancel_unconfirmed",
        cancel_requested=True,
    )
    controller._runs[run.run_id] = run
    controller._poll = AsyncMock(side_effect=AssertionError("must not poll"))  # type: ignore[method-assign]
    controller.start_monitoring()
    try:
        await asyncio.sleep(0.08)
        assert run.phase == "cancel_unconfirmed"
        controller._poll.assert_not_awaited()  # type: ignore[attr-defined]
    finally:
        await controller.close()


@pytest.mark.asyncio
async def test_monitor_caps_concurrent_status_refreshes(tmp_path: Path) -> None:
    """Many active runs cannot cause unbounded concurrent backend refreshes."""
    controller = OpenCodeController(
        "opencode", "provider/model", monitor_interval_s=0.02
    )
    runs = [
        RunState(f"run_many_{i}", f"ses_many_{i}", tmp_path, "plan") for i in range(12)
    ]
    controller._runs.update({run.run_id: run for run in runs})
    active = 0
    peak = 0
    finished = 0
    all_done = asyncio.Event()

    async def fake_poll(run: RunState) -> None:
        nonlocal active, peak, finished
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.015)
            run.phase = "completed"
            controller._notify(run)
            finished += 1
            if finished == len(runs):
                all_done.set()
        finally:
            active -= 1

    controller._poll = fake_poll  # type: ignore[method-assign]
    controller.start_monitoring()
    controller.start_monitoring()
    try:
        await asyncio.wait_for(all_done.wait(), timeout=2)
        assert peak == 3
        assert finished == 12
        assert all(run.phase == "completed" for run in runs)
    finally:
        await controller.close()
    assert controller.monitoring is False


def test_restore_persists_permission_phase_without_requests(tmp_path: Path) -> None:
    """A saved blocked run with no outstanding request becomes durably interrupted."""
    db = tmp_path / "permissions" / "runs.sqlite3"
    store = RunStore(db)
    store.save(_saved_run(tmp_path, run_id="run_permission", phase="needs_permission"))
    restored = OpenCodeController("opencode", "provider/model", state_path=db)
    assert restored.get("run_permission")["status"] == "interrupted"
    assert (
        next(r for r in store.load_all() if r["run_id"] == "run_permission")["phase"]
        == "interrupted"
    )
