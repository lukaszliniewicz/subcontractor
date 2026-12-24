# pyright: reportPrivateUsage=false
"""Continuation regressions for admission, recovery and command cancellation."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path


class Reply:
    """Minimal decoded OpenCode API envelope."""

    def __init__(self, data: object) -> None:
        """Store the returned data."""
        self.data = data

    def json(self) -> object:
        """Return the mocked data."""
        return self.data


@pytest.mark.asyncio
async def test_admission_rechecks_stale_run_when_capacity_full(tmp_path: Path) -> None:
    """A remotely finished run must not occupy the only slot indefinitely."""
    c = OpenCodeController("opencode", "provider/model", max_concurrent_runs=1)
    stale = RunState("run_stale", "ses_stale", tmp_path, "plan")
    c._runs[stale.run_id] = stale
    c._ensure_server = AsyncMock()
    polled: list[str] = []

    async def refresh(run: RunState) -> None:
        polled.append(run.run_id)
        run.phase = "completed"

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        assert path == "/api/session"
        return Reply({"data": {"id": "ses_new"}})

    c._poll = refresh  # type: ignore[method-assign]
    c._request = request  # type: ignore[method-assign]
    c._post_prompt = AsyncMock(return_value={})
    c.wait = AsyncMock(return_value={"ok": True, "run_id": "run_new"})  # type: ignore[method-assign]
    result = await c.start("fresh task", tmp_path, "plan", 0)
    assert result["ok"] is True
    assert polled == [stale.run_id]
    assert c._launching == 0


@pytest.mark.asyncio
async def test_admission_after_reconciliation_never_overbooks(tmp_path: Path) -> None:
    """Two independent starts competing for one freed slot cannot both enter."""
    c = OpenCodeController("opencode", "provider/model", max_concurrent_runs=1)
    stale = RunState("run_old", "ses_old", tmp_path, "plan")
    c._runs[stale.run_id] = stale
    entered = asyncio.Event()
    released = asyncio.Event()
    sessions: list[str] = []

    async def refresh(run: RunState) -> None:
        run.phase = "completed"

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        sessions.append(path)
        entered.set()
        await released.wait()
        return Reply({"data": {"id": "ses_admitted"}})

    c._ensure_server = AsyncMock()
    c._poll = refresh  # type: ignore[method-assign]
    c._request = request  # type: ignore[method-assign]
    c._post_prompt = AsyncMock(return_value={})
    c.wait = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]

    first = asyncio.create_task(c.start("first", tmp_path, "plan", 0))
    await asyncio.wait_for(entered.wait(), timeout=1)
    second = asyncio.create_task(c.start("second", tmp_path, "plan", 0))
    try:
        with pytest.raises(RuntimeError, match="maximum concurrent"):
            await asyncio.wait_for(second, timeout=1)
    finally:
        released.set()
    assert (await asyncio.wait_for(first, timeout=1))["ok"] is True
    assert len(sessions) == 1


@pytest.mark.asyncio
async def test_cancel_interrupts_without_waiting_for_trailing_poll(
    tmp_path: Path,
) -> None:
    """A slow informational poll cannot block cancellation of an acknowledged prompt."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_poll", "ses_poll", tmp_path, "plan")
    c._runs[run.run_id] = run
    poll_entered = asyncio.Event()
    poll_released = asyncio.Event()

    async def slow_poll(run: RunState) -> None:
        del run
        poll_entered.set()
        await poll_released.wait()

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        return Reply({"data": {} if path == "/api/session/active" else []})

    c._post_prompt = AsyncMock(return_value={})
    c._poll = slow_poll  # type: ignore[method-assign]
    c._request = request  # type: ignore[method-assign]
    c._refresh_children = AsyncMock(return_value=True)
    c._interrupt_session = AsyncMock(return_value=True)
    message = asyncio.create_task(c.message(run.run_id, "first", "queue"))
    await asyncio.wait_for(poll_entered.wait(), timeout=1)
    try:
        cancelled = await asyncio.wait_for(c.cancel(run.run_id), timeout=0.4)
        assert cancelled["status"] == "cancelled"
    finally:
        poll_released.set()
    await asyncio.wait_for(message, timeout=1)
    c._interrupt_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_timeout_still_attempts_backend_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when an in-flight POST stalls, cancellation must attempt an interrupt."""
    from subcontractor import controller  # noqa: PLC0415

    monkeypatch.setattr(controller, "_CONTROL_DRAIN_TIMEOUT_S", 0.02, raising=False)
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_pending", "ses_pending", tmp_path, "plan", inflight_controls=1)
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(return_value=True)
    c._interrupt_session = AsyncMock(return_value=True)

    async def inactive_backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        return Reply({"data": {} if path == "/api/session/active" else []})

    c._request = inactive_backend  # type: ignore[method-assign]
    result = await asyncio.wait_for(c.cancel(run.run_id), timeout=1.5)
    assert result["status"] == "cancel_unconfirmed"
    c._interrupt_session.assert_awaited()


@pytest.mark.asyncio
async def test_missing_session_dismisses_stale_permissions(tmp_path: Path) -> None:
    """A recovered permission for a missing session cannot remain pending forever."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_gone", "ses_gone", tmp_path, "plan", phase="needs_permission")
    run.pending_permissions = {"perm1": {"sessionID": run.session_id, "action": "read"}}
    c._runs[run.run_id] = run

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == f"/api/session/{run.session_id}":
            req = httpx.Request("GET", f"http://localhost{path}")
            res = httpx.Response(404, request=req)
            message = "session missing"
            raise httpx.HTTPStatusError(message, request=req, response=res)
        if path == "/api/experimental/job":
            return Reply({"data": []})
        return Reply({"data": {}})

    c._request = request  # type: ignore[method-assign]
    await c._poll(run)
    assert run.phase == "failed"
    assert run.pending_permissions == {}
    assert "not found" in (run.error or "")


def test_invalid_saved_run_fields_do_not_crash_recovery(tmp_path: Path) -> None:
    """Bad but valid JSON must not break the entire run inventory."""
    db = tmp_path / "runstore" / "runs.db"
    store = RunStore(db)
    valid = {
        "run_id": "good",
        "session_id": "ses_good",
        "directory": str(tmp_path),
        "agent": "plan",
        "phase": "completed",
        "created_at": 123.0,
        "result": "saved",
    }
    store.save(valid)
    invalid = [
        {"run_id": "bad_date", "created_at": "oops"},
        {"run_id": "bad_activity", "activity": "garbage"},
        {"run_id": "bad_phase", "phase": "evaporating"},
        {"run_id": "bad_messages", "assistant_texts": {"id": 73}},
        {"run_id": "bad_offset", "output_base": -1},
    ]
    for item in invalid:
        store.save({**valid, **item})
    c = OpenCodeController("opencode", "provider/model", state_path=db)
    assert [item["run_id"] for item in c.list_runs()] == ["good"]
    assert c.get("good")["status"] == "completed"


@pytest.mark.asyncio
async def test_child_discovery_follows_opaque_cursor_pages(tmp_path: Path) -> None:
    """Discover all 52 children across two paged OpenCode responses."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_paged", "ses_root", tmp_path, "plan")
    params_seen: list[dict[str, str]] = []

    async def pages(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method
        assert path == "/api/session"
        params = cast("dict[str, str]", kwargs["params"])
        if params["parentID"] == "ses_root":
            params_seen.append(params)
            if params.get("cursor") == "after_first":
                return Reply(
                    {
                        "data": [{"id": "child_50"}, {"id": "child_51"}],
                        "cursor": {"next": None},
                    }
                )
            return Reply(
                {
                    "data": [{"id": f"child_{i}"} for i in range(50)],
                    "cursor": {"next": "after_first"},
                }
            )
        return Reply({"data": [], "cursor": {"next": None}})

    c._request = pages  # type: ignore[method-assign]
    assert await c._refresh_children(run) is True
    assert len(run.child_sessions) == 52
    assert params_seen == [
        {"parentID": "ses_root", "limit": "51"},
        {"parentID": "ses_root", "cursor": "after_first"},
    ]


@pytest.mark.asyncio
async def test_repeated_child_cursor_fails_closed(tmp_path: Path) -> None:
    """A corrupt or looping cursor never yields false complete discovery."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_loop", "ses_root", tmp_path, "plan")
    requests = 0

    async def loop(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, path, kwargs
        nonlocal requests
        requests += 1
        return Reply(
            {
                "data": [{"id": "child_one"}],
                "cursor": {"next": "same"},
            }
        )

    c._request = loop  # type: ignore[method-assign]
    assert await c._refresh_children(run) is False
    assert requests == 4  # Both root and discovered child have looping pages.


@pytest.mark.asyncio
async def test_incomplete_child_discovery_prevents_parent_completion(
    tmp_path: Path,
) -> None:
    """An unknown active child must not be masked by a completed root outcome."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_unknown_child", "ses_root", tmp_path, "plan")
    c._list_messages = AsyncMock(return_value=[])

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session":
            return Reply(
                {
                    "data": [{"id": f"child_{i}"} for i in range(51)],
                    "cursor": {"next": None},
                }
            )
        if path == "/api/session/active":
            return Reply({"data": {}})
        if path == "/api/session/ses_root":
            return Reply({"data": {"outcome": "succeeded"}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert run.phase == "running"
    assert run.warning is not None
    assert "child discovery incomplete" in run.warning


@pytest.mark.asyncio
async def test_unconfirmed_cancellation_can_be_retried_after_recovery(
    tmp_path: Path,
) -> None:
    """An unconfirmed stop must remain recoverable by retry, then free its slot."""
    c = OpenCodeController("opencode", "provider/model", max_concurrent_runs=1)
    run = RunState("run_uncertain", "ses_uncertain", tmp_path, "plan")
    c._runs[run.run_id] = run
    busy = True
    interrupts: list[str] = []

    async def interrupt(session_id: str) -> bool:
        interrupts.append(session_id)
        return not busy

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: "busy"} if busy else {}})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": "interrupted" if not busy else None}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    c._refresh_children = AsyncMock(return_value=True)
    c._interrupt_session = interrupt  # type: ignore[method-assign]
    first = await c.cancel(run.run_id)
    assert first["status"] == "cancel_unconfirmed"
    assert run.cancel_requested is True
    busy = False
    second = await c.cancel(run.run_id)
    assert second["status"] == "cancelled"
    assert c._launching == 0
    assert len(interrupts) >= 4
    assert run.phase == "cancelled"


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_abort_shared_poll(tmp_path: Path) -> None:
    """Timeout of one HTTP client cannot cancel the other client's refresh."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_shared", "ses_shared", tmp_path, "plan")
    started = asyncio.Event()
    release = asyncio.Event()
    polls = 0

    async def slow_poll(run: RunState) -> None:
        del run
        nonlocal polls
        polls += 1
        started.set()
        await release.wait()

    c._poll_serial = slow_poll  # type: ignore[method-assign]
    first = asyncio.create_task(c._poll(run))
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(c._poll(run))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(first, timeout=0.02)
        assert second.done() is False
        release.set()
        await asyncio.wait_for(second, timeout=1)
        assert polls == 1
    finally:
        release.set()


def test_state_db_refuses_second_writer_process(tmp_path: Path) -> None:
    """A second HTTP/stdio process cannot restore and overwrite the same DB."""
    db = tmp_path / "owned" / "runs.db"
    first = RunStore(db)
    first.save(
        {
            "run_id": "test_lock",
            "session_id": "ses_lock",
            "directory": str(tmp_path),
            "agent": "plan",
        }
    )
    # Same-process restoration is intentional in the existing unit suite.
    assert RunStore(db).load_all()[0]["run_id"] == "test_lock"
    program = (
        "import sys; from pathlib import Path; "
        "from subcontractor.state_store import RunStore; "
        "RunStore(Path(sys.argv[1]))"
    )
    result = subprocess.run(  # noqa: S603 - fixed Python executable and test code
        [sys.executable, "-c", program, str(db)],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "another Subcontractor service already uses" in result.stderr


@pytest.mark.asyncio
async def test_cancel_backend_exception_never_leaves_running_fenced(
    tmp_path: Path,
) -> None:
    """An internal cancellation error stays recoverable, not eternally running."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_cancel_exception", "ses_cancel_exception", tmp_path, "plan")
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(side_effect=RuntimeError("backend unavailable"))
    response = await c.cancel(run.run_id)
    assert response["ok"] is False
    assert response["status"] == "cancel_unconfirmed"
    assert run.phase == "cancel_unconfirmed"
    assert run.cancel_requested is True


@pytest.mark.asyncio
async def test_cancel_client_disconnect_marks_unconfirmed(tmp_path: Path) -> None:
    """Cancelling the MCP request must leave an explicit recovery status."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_cancel_disconnect", "ses_cancel_disconnect", tmp_path, "plan")
    c._runs[run.run_id] = run
    interrupt_entered = asyncio.Event()

    async def slow_interrupt(session_id: str) -> bool:
        del session_id
        interrupt_entered.set()
        await asyncio.Event().wait()
        return True

    c._refresh_children = AsyncMock(return_value=True)
    c._interrupt_session = slow_interrupt  # type: ignore[method-assign]
    c._request = AsyncMock(return_value=Reply({"data": []}))  # type: ignore[method-assign]
    task = asyncio.create_task(c.cancel(run.run_id))
    await asyncio.wait_for(interrupt_entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    assert run.phase == "cancel_unconfirmed"
    assert run.cancel_requested is True


@pytest.mark.asyncio
async def test_child_discovery_rejects_other_root_session(tmp_path: Path) -> None:
    """A bad parent response cannot hijack another independently owned root."""
    c = OpenCodeController("opencode", "provider/model")
    a = RunState("run_a", "ses_a", tmp_path, "plan")
    b = RunState("run_b", "ses_b", tmp_path, "plan")
    c._runs.update({a.run_id: a, b.run_id: b})
    c._session_to_run.update({a.session_id: a.run_id, b.session_id: b.run_id})

    async def wrong_parent(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, path
        parent = kwargs["params"]["parentID"]
        return Reply(
            {
                "data": [{"id": b.session_id}] if parent == a.session_id else [],
                "cursor": {"next": None},
            }
        )

    c._request = wrong_parent  # type: ignore[method-assign]
    assert await c._refresh_children(a) is False
    assert b.session_id not in a.child_sessions
    assert c._session_to_run[b.session_id] == b.run_id


@pytest.mark.asyncio
async def test_partial_child_page_survives_later_cursor_failure(tmp_path: Path) -> None:
    """Known children remain available to cancellation after page-two failure."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_page_err", "ses_root", tmp_path, "plan")

    async def page_then_failure(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        del method, path
        if kwargs["params"].get("cursor"):
            request = httpx.Request("GET", "http://localhost/api/session")
            message = "connection lost"
            raise httpx.ConnectError(message, request=request)
        return Reply({"data": [{"id": "child_known"}], "cursor": {"next": "next"}})

    c._request = page_then_failure  # type: ignore[method-assign]
    assert await c._refresh_children(run) is False
    assert "child_known" in run.child_sessions


@pytest.mark.asyncio
async def test_start_returns_run_id_if_trailing_status_poll_fails(
    tmp_path: Path,
) -> None:
    """Once created, an agent should never become unreachable due to a late poll."""
    c = OpenCodeController("opencode", "provider/model")
    c._ensure_server = AsyncMock()

    async def session_create(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        assert path == "/api/session"
        return Reply({"data": {"id": "ses_unreachable"}})

    c._request = session_create  # type: ignore[method-assign]
    c._post_prompt = AsyncMock(return_value={})
    c.wait = AsyncMock(side_effect=RuntimeError("poll failed"))  # type: ignore[method-assign]
    result = await c.start("important job", tmp_path, "plan", 5)
    assert result["ok"] is True
    assert result["run_id"] in {item["run_id"] for item in c.list_runs()}
    assert "poll failed" in result.get("warning", "")


@pytest.mark.asyncio
async def test_admission_retries_unconfirmed_cancellation_before_rejecting(
    tmp_path: Path,
) -> None:
    """A verified stopped run releases its slot without a separate human retry."""
    c = OpenCodeController("opencode", "provider/model", max_concurrent_runs=1)
    run = RunState(
        "run_old_cancel",
        "ses_old_cancel",
        tmp_path,
        "plan",
        phase="cancel_unconfirmed",
    )
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(return_value=True)
    c._interrupt_session = AsyncMock(return_value=True)
    c._ensure_server = AsyncMock()

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del kwargs
        if method == "POST" and path == "/api/session":
            return Reply({"data": {"id": "ses_new"}})
        return Reply({"data": {} if path == "/api/session/active" else []})

    c._request = backend  # type: ignore[method-assign]
    c._post_prompt = AsyncMock(return_value={})
    c.wait = AsyncMock(return_value={"ok": True, "run_id": "new"})  # type: ignore[method-assign]
    result = await c.start("another task", tmp_path, "plan", 0)
    assert result["ok"] is True
    assert run.phase == "cancelled"
    c._interrupt_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_full_capacity_rotates_which_stale_runs_are_refreshed(
    tmp_path: Path,
) -> None:
    """An older live run cannot prevent the youngest stale run being checked."""
    c = OpenCodeController("opencode", "provider/model", max_concurrent_runs=3)
    runs = [
        RunState(f"run_{n}", f"ses_{n}", tmp_path, "plan", created_at=float(n))
        for n in range(3)
    ]
    c._runs.update({run.run_id: run for run in runs})
    polled: list[str] = []

    async def refresh(run: RunState) -> None:
        polled.append(run.run_id)
        if run.run_id == "run_2":
            run.phase = "completed"

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        assert path == "/api/session"
        return Reply({"data": {"id": "ses_new"}})

    c._poll = refresh  # type: ignore[method-assign]
    c._ensure_server = AsyncMock()
    c._request = backend  # type: ignore[method-assign]
    c._post_prompt = AsyncMock(return_value={})
    c.wait = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="maximum concurrent"):
        await c.start("first attempt", tmp_path, "plan", 0)
    assert polled == ["run_0", "run_1"]
    assert (await c.start("second attempt", tmp_path, "plan", 0))["ok"] is True
    assert "run_2" in polled


@pytest.mark.asyncio
async def test_last_pending_dispatch_triggers_post_cancel_retry(tmp_path: Path) -> None:
    """If a late POST lands after uncertain stop, retry the stop automatically."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_late",
        "ses_late",
        tmp_path,
        "plan",
        phase="cancel_unconfirmed",
        cancel_requested=True,
        inflight_controls=1,
    )
    c._runs[run.run_id] = run

    async def acknowledge_retry(run_id: str, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        del kwargs
        assert run_id == run.run_id
        run.phase = "cancelled"
        return {"ok": True, "run_id": run_id, "status": "cancelled"}

    c._cancel_serial = acknowledge_retry  # type: ignore[method-assign]
    await c._finish_control(run)
    assert run.reconcile_task is not None
    response = await asyncio.wait_for(run.reconcile_task, timeout=1)
    assert response["status"] == "cancelled"
    assert run.phase == "cancelled"
    assert run.inflight_controls == 0


@pytest.mark.asyncio
async def test_controller_close_cancels_shared_status_refresh(tmp_path: Path) -> None:
    """Shutdown should not close HTTP transport under a still-running poll."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_shutdown", "ses_shutdown", tmp_path, "plan")
    c._runs[run.run_id] = run
    entered = asyncio.Event()

    async def never_finish(run: RunState) -> None:
        del run
        entered.set()
        await asyncio.Event().wait()

    c._poll_serial = never_finish  # type: ignore[method-assign]
    waiting = asyncio.create_task(c._poll(run))
    await asyncio.wait_for(entered.wait(), timeout=1)
    await asyncio.wait_for(c.close(), timeout=1)
    with pytest.raises(asyncio.CancelledError):
        await waiting


def test_restore_never_adopts_another_roots_session(tmp_path: Path) -> None:
    """A corrupted saved child mapping cannot extend cancellation into another run."""
    db = tmp_path / "ownership" / "runs.db"
    store = RunStore(db)
    store.save(
        {
            "run_id": "run_a",
            "session_id": "ses_a",
            "directory": str(tmp_path),
            "agent": "plan",
            "created_at": 2.0,
            "phase": "interrupted",
            "children": ["ses_b", "ses_a_child"],
        }
    )
    store.save(
        {
            "run_id": "run_b",
            "session_id": "ses_b",
            "directory": str(tmp_path),
            "agent": "plan",
            "created_at": 1.0,
            "phase": "interrupted",
        }
    )
    c = OpenCodeController("opencode", "provider/model", state_path=db)
    assert c._session_to_run["ses_b"] == "run_b"
    assert "ses_b" not in c._runs["run_a"].child_sessions
    assert "ses_a_child" in c._runs["run_a"].child_sessions
    assert "child" in (c._runs["run_a"].warning or "")


def test_restored_collections_respect_runtime_limits(tmp_path: Path) -> None:
    """Large persisted histories must not evade the active-run memory caps."""
    db = tmp_path / "bounded" / "runs.db"
    store = RunStore(db)
    store.save(
        {
            "run_id": "run_bulk",
            "session_id": "ses_bulk",
            "directory": str(tmp_path),
            "agent": "plan",
            "phase": "completed",
            "children": [f"ses_{n}" for n in range(600)],
            "activity": [{"type": "test", "seq": n} for n in range(550)],
            "seen_message_ids": [f"msg_{n}" for n in range(6000)],
            "assistant_texts": {f"msg_{n}": "text" for n in range(200)},
            "tool_states": {f"tool_{n}": "completed" for n in range(600)},
            "result": "x" * 1_050_000,
        }
    )
    c = OpenCodeController("opencode", "provider/model", state_path=db)
    run = c._runs["run_bulk"]
    assert len(run.child_sessions) <= 512
    assert len(run.activity) <= 500
    assert len(run.seen_message_ids) <= 5000
    assert len(run.assistant_texts) <= 150
    assert len(run.tool_states) <= 500
    assert len(run.result) <= 1_000_000
    assert run.output_base == 50_000


@pytest.mark.asyncio
async def test_exactly_fifty_children_no_cursor_is_complete(tmp_path: Path) -> None:
    """Explicit limit=51 disambiguates 50 children from a truncated page."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_exact50", "ses_root", tmp_path, "plan")
    initial_params: dict[str, str] = {}

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method
        assert path == "/api/session"
        params = cast("dict[str, str]", kwargs["params"])
        if params["parentID"] == run.session_id:
            initial_params.update(params)
            return Reply(
                {
                    "data": [{"id": f"child_{n}"} for n in range(50)],
                    "cursor": {"next": None},
                }
            )
        return Reply({"data": [], "cursor": {"next": None}})

    c._request = backend  # type: ignore[method-assign]
    assert await c._refresh_children(run) is True
    assert len(run.child_sessions) == 50
    assert initial_params == {"parentID": "ses_root", "limit": "51"}


@pytest.mark.asyncio
async def test_completed_run_survives_backend_session_disappearance(
    tmp_path: Path,
) -> None:
    """A completed run is durable even after its former OpenCode worker exits."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_finished",
        "ses_lost",
        tmp_path,
        "plan",
        phase="completed",
        result="Persisted finished answer",
    )
    c._runs[run.run_id] = run

    async def missing_backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        req = httpx.Request("GET", f"http://127.0.0.1{path}")
        resp = httpx.Response(404, request=req)
        reason = "old backend unavailable"
        raise httpx.HTTPStatusError(reason, request=req, response=resp)

    c._request = missing_backend  # type: ignore[method-assign]
    await c._poll(run)
    assert run.phase == "completed"
    assert run.result == "Persisted finished answer"
    assert c.get(run.run_id)["status"] == "completed"


@pytest.mark.asyncio
async def test_zero_wait_start_returns_without_initial_backend_poll(
    tmp_path: Path,
) -> None:
    """A zero-second launch acknowledges the submitted work immediately."""
    c = OpenCodeController("opencode", "provider/model")
    c._ensure_server = AsyncMock()

    async def session_create(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        assert path == "/api/session"
        return Reply({"data": {"id": "ses_immediate"}})

    c._request = session_create  # type: ignore[method-assign]
    c._post_prompt = AsyncMock(return_value={})
    c.wait = AsyncMock(side_effect=AssertionError("should not poll"))  # type: ignore[method-assign]
    started = await c.start("quick task", tmp_path, "plan", 0)
    assert started["ok"] is True
    assert started["status"] == "running"
    assert started["run_id"] in {item["run_id"] for item in c.list_runs()}
    assert started["activity"][-1]["type"] == "run.started"
    c.wait.assert_not_awaited()  # type: ignore[attr-defined]


def test_invalid_newer_root_does_not_hide_valid_saved_run(tmp_path: Path) -> None:
    """Malformed records must not participate in root-session ownership elections."""
    import sqlite3  # noqa: PLC0415

    db = tmp_path / "collision" / "runs.db"
    store = RunStore(db)
    good = {
        "run_id": "run_healthy",
        "session_id": "ses_one",
        "directory": str(tmp_path),
        "agent": "plan",
        "created_at": 123.0,
        "phase": "completed",
        "result": "valuable finished output",
    }
    store.save(good)
    store.save({**good, "run_id": "run_corrupt", "created_at": "invalid"})
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE runs SET updated_at = '2026-11-09 00:00:00' WHERE run_id = ?",
            ("run_healthy",),
        )
        connection.execute(
            "UPDATE runs SET updated_at = '2026-11-10 00:00:00' WHERE run_id = ?",
            ("run_corrupt",),
        )
    c = OpenCodeController("opencode", "provider/model", state_path=db)
    assert [item["run_id"] for item in c.list_runs()] == ["run_healthy"]
    assert c.get("run_healthy")["output_text"] == "valuable finished output"


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "interrupted"])
@pytest.mark.asyncio
async def test_cancel_already_idle_terminal_outcome_frees_slot(
    tmp_path: Path,
    outcome: str,
) -> None:
    """The idle interrupt signal plus terminal backend outcome is sufficient."""
    c = OpenCodeController("opencode", "provider/model", max_concurrent_runs=1)
    run = RunState("run_idle", "ses_idle", tmp_path, "plan")
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(return_value=True)
    c._interrupt_session = AsyncMock(return_value=False)

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {}})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": outcome}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    result = await c.cancel(run.run_id)
    assert result["status"] == "cancelled"
    assert result["ok"] is True
    assert result["interrupt_evidence"][run.session_id] == "idle"
    assert run.phase == "cancelled"


@pytest.mark.asyncio
async def test_wait_zero_does_not_duplicate_child_discovery(tmp_path: Path) -> None:
    """A zero-second waiter must not re-walk all children after its status poll."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_discovery", "ses_discovery", tmp_path, "plan")
    c._runs[run.run_id] = run
    child_scan = AsyncMock(return_value=True)
    c._refresh_children = child_scan  # type: ignore[method-assign]

    async def one_poll(run: RunState) -> None:
        await c._refresh_children(run)

    c._poll = one_poll  # type: ignore[method-assign]
    result = await c.wait(run.run_id, wait_seconds=0)
    assert result["ok"] is True
    child_scan.assert_awaited_once()


@pytest.mark.asyncio
async def test_wait_deadline_bounds_slow_backend_status_poll(
    tmp_path: Path,
) -> None:
    """A stalled backend refresh cannot exceed the caller's wait budget."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_slow_poll", "ses_slow_poll", tmp_path, "plan")
    c._runs[run.run_id] = run

    async def slow_refresh(run: RunState) -> None:
        del run
        await asyncio.sleep(0.5)

    c._poll = slow_refresh  # type: ignore[method-assign]
    began = asyncio.get_running_loop().time()
    result = await c.wait(run.run_id, wait_seconds=0.04)
    elapsed = asyncio.get_running_loop().time() - began
    assert elapsed < 0.2
    assert result["status"] == "running"
    assert "progress" in result.get("warning", "")


@pytest.mark.asyncio
async def test_zero_wait_bounds_slow_backend_status_poll(tmp_path: Path) -> None:
    """Even a refresh-only caller has a short finite backend I/O budget."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_slow_zero", "ses_slow_zero", tmp_path, "plan")
    c._runs[run.run_id] = run

    async def slow_refresh(run: RunState) -> None:
        del run
        await asyncio.sleep(2)

    c._poll = slow_refresh  # type: ignore[method-assign]
    began = asyncio.get_running_loop().time()
    result = await c.wait(run.run_id, wait_seconds=0)
    elapsed = asyncio.get_running_loop().time() - began
    assert elapsed < 1.3
    assert result["status"] == "running"
    assert "progress" in result.get("warning", "")


@pytest.mark.asyncio
async def test_root_with_140_children_can_reach_completed(tmp_path: Path) -> None:
    """An orchestration above the old 127-child cap must not wedge forever."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_many_children", "ses_parent", tmp_path, "plan")
    c._runs[run.run_id] = run
    c._session_to_run[run.session_id] = run.run_id
    c._list_messages = AsyncMock(return_value=[])

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method
        if path == "/api/session":
            params = kwargs["params"]
            if params["parentID"] == run.session_id:
                start = int(params.get("cursor", "0"))
                size = int(params.get("limit", "50"))
                stop = min(start + size, 140)
                return Reply(
                    {
                        "data": [{"id": f"child_{i}"} for i in range(start, stop)],
                        "cursor": {"next": str(stop) if stop < 140 else None},
                    }
                )
            return Reply({"data": [], "cursor": {"next": None}})
        if path == "/api/session/active":
            return Reply({"data": {}})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": "succeeded"}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert len(run.child_sessions) == 140
    assert run.phase == "completed"
    assert run.warning is None


@pytest.mark.asyncio
async def test_child_permissions_are_fetched_with_bounded_concurrency(
    tmp_path: Path,
) -> None:
    """Parallel permission reads speed up deep runs without unbounded fan-out."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_permission_load",
        "ses_parent",
        tmp_path,
        "plan",
        child_sessions={f"child_{i}" for i in range(50)},
    )
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(return_value=True)
    c._list_messages = AsyncMock(return_value=[])
    active = 0
    maximum = 0

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        nonlocal active, maximum
        if "/permission" in path and "/child_" in path:
            active += 1
            maximum = max(maximum, active)
            try:
                await asyncio.sleep(0.003)
            finally:
                active -= 1
            return Reply({"data": []})
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: {"type": "running"}}})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": None}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert 2 <= maximum <= 8
    assert run.phase == "running"


@pytest.mark.asyncio
async def test_completed_child_discovery_is_reused_for_short_period(
    tmp_path: Path,
) -> None:
    """The same root graph should not be traversed on every 0.5-second poll."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState("run_cached", "ses_parent", tmp_path, "plan")
    c._runs[run.run_id] = run
    c._list_messages = AsyncMock(return_value=[])
    root_scans = 0

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        nonlocal root_scans
        if path == "/api/session":
            root_scans += 1
            return Reply({"data": [], "cursor": {"next": None}})
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: {"type": "running"}}})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": None}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert root_scans == 1
    await c._poll(run)
    assert root_scans == 1
    run.child_refresh_at = 0
    await c._poll(run)
    assert root_scans == 2
    assert run.phase == "running"


@pytest.mark.asyncio
async def test_recent_child_permissions_are_not_requeried_every_poll(
    tmp_path: Path,
) -> None:
    """Repeated client status checks reuse a very short child-permission cache."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_perm_cache",
        "ses_root",
        tmp_path,
        "plan",
        child_sessions={"ses_child"},
    )
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(return_value=True)
    c._list_messages = AsyncMock(return_value=[])
    child_permission_gets = 0

    async def backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        nonlocal child_permission_gets
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: {"type": "running"}}})
        if path == "/api/session/ses_child/permission":
            child_permission_gets += 1
            return Reply({"data": []})
        if path == "/api/session/ses_root":
            return Reply({"data": {"outcome": None}})
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert child_permission_gets == 1
    await c._poll(run)
    assert child_permission_gets == 1
    run.child_permission_refresh_at = 0
    await c._poll(run)
    assert child_permission_gets == 2
    assert run.phase == "running"


def test_restored_cancel_intent_is_preserved_and_future_schema_is_rejected(
    tmp_path: Path,
) -> None:
    """Unconfirmed cancellations remain fenced after restart; v2 never loads as v1."""
    db = tmp_path / "compat" / "runs.db"
    store = RunStore(db)
    common = {
        "session_id": "ses_uncertain",
        "directory": str(tmp_path),
        "agent": "plan",
        "created_at": 1.0,
    }
    # Older records have no explicit cancellation-intent field.
    store.save(
        {
            **common,
            "run_id": "run_old_unconfirmed",
            "phase": "cancel_unconfirmed",
        }
    )
    store.save(
        {
            **common,
            "run_id": "run_future",
            "session_id": "ses_future",
            "schema_version": 99,
        }
    )
    c = OpenCodeController("opencode", "provider/model", state_path=db)
    assert [item["run_id"] for item in c.list_runs()] == ["run_old_unconfirmed"]
    run = c._runs["run_old_unconfirmed"]
    assert run.phase == "cancel_unconfirmed"
    assert run.cancel_requested is True


@pytest.mark.asyncio
async def test_lost_root_session_releases_unconfirmed_slot_after_restart(
    tmp_path: Path,
) -> None:
    """A vanished backend cannot permanently strand an uncertain cancellation."""
    db = tmp_path / "lost_root" / "runs.sqlite3"
    store = RunStore(db)
    store.save(
        {
            "run_id": "run_lost_root",
            "session_id": "ses_lost_root",
            "directory": str(tmp_path),
            "agent": "plan",
            "created_at": 100.0,
            "phase": "cancel_unconfirmed",
            "cancel_requested": True,
            "error": "previous cancellation unconfirmed",
        }
    )
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=db, max_concurrent_runs=1
    )
    restored = controller._runs["run_lost_root"]
    assert restored.cancel_requested is True

    async def disappeared(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {}})
        if path == "/api/experimental/job":
            return Reply({"data": []})
        request = httpx.Request("GET", f"http://localhost{path}")
        response = httpx.Response(404, request=request)
        reason = "session no longer exists"
        raise httpx.HTTPStatusError(reason, request=request, response=response)

    controller._request = disappeared  # type: ignore[method-assign]
    result = await controller.cancel(restored.run_id)
    assert result["status"] == "cancelled"
    assert result["ok"] is True
    assert result["errors"] == {}
    assert result["interrupt_evidence"][restored.session_id] == "idle"
    assert restored.phase == "cancelled"

    # The once-unconfirmed cancellation must no longer occupy the root limit.
    await controller._reserve_capacity()
    assert controller._launching == 1
    controller._launching -= 1

    # A subsequent restart must preserve the successfully settled phase.
    recovered = OpenCodeController(
        "opencode", "provider/model", state_path=db, max_concurrent_runs=1
    )
    assert recovered.get(restored.run_id)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_missing_root_does_not_clear_still_active_child(tmp_path: Path) -> None:
    """A deleted parent does not justify losing track of an active descendant."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_missing_parent_active_child",
        "ses_absent_parent",
        tmp_path,
        "plan",
        phase="cancel_unconfirmed",
        cancel_requested=True,
        child_sessions={"ses_surviving_child"},
    )
    controller._runs[run.run_id] = run

    async def partly_gone(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        if path == "/api/session/active":
            return Reply({"data": {"ses_surviving_child": {"type": "running"}}})
        if (
            path == "/api/session"
            and kwargs["params"]["parentID"] == "ses_surviving_child"
        ):
            return Reply({"data": [], "cursor": {"next": None}})
        if method == "POST" and path.endswith("/interrupt"):
            return Reply({"interrupted": False})
        if path == "/api/session/ses_surviving_child/inbox":
            return Reply({"data": []})
        if path == "/api/session/ses_surviving_child":
            return Reply({"data": {"outcome": None}})
        request = httpx.Request(method, f"http://localhost{path}")
        response = httpx.Response(404, request=request)
        reason = "root no longer exists"
        raise httpx.HTTPStatusError(reason, request=request, response=response)

    controller._request = partly_gone  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["ok"] is False
    assert result["status"] == "cancel_unconfirmed"
    assert result["still_active"] == ["ses_surviving_child"]
    assert run.phase == "cancel_unconfirmed"


@pytest.mark.asyncio
async def test_missing_child_clears_stale_permission_without_losing_live_root(
    tmp_path: Path,
) -> None:
    """A confirmed deleted child must not leave a live root permission-blocked."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_stale_child_perm",
        "ses_live_root",
        tmp_path,
        "plan",
        phase="needs_permission",
        child_sessions={"ses_gone_child"},
    )
    run.pending_permissions = {
        "permission_gone": {"id": "permission_gone", "sessionID": "ses_gone_child"}
    }
    c._runs[run.run_id] = run
    c._list_messages = AsyncMock(return_value=[])

    async def backend(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        if path == "/api/session/active":
            return Reply({"data": {"ses_live_root": {"type": "running"}}})
        if path == "/api/session":
            parent = kwargs["params"]["parentID"]
            if parent == "ses_live_root":
                return Reply(
                    {"data": [{"id": "ses_gone_child"}], "cursor": {"next": None}}
                )
            assert parent == "ses_gone_child"
        elif path == "/api/session/ses_live_root":
            return Reply({"data": {"outcome": None}})
        elif (
            path.endswith(("/permission", "/form", "/inbox"))
            and "ses_live_root" in path
        ):
            return Reply({"data": []})

        request = httpx.Request(method, f"http://localhost{path}")
        response = httpx.Response(404, request=request)
        reason = "child no longer exists"
        raise httpx.HTTPStatusError(reason, request=request, response=response)

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert run.phase == "running"
    assert run.pending_permissions == {}
    assert run.child_sessions == {"ses_gone_child"}


@pytest.mark.asyncio
async def test_child_permission_404_preserves_request_if_child_still_exists(
    tmp_path: Path,
) -> None:
    """An uncertain child permission lookup cannot silently authorise new work."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_child_permission_uncertain",
        "ses_root",
        tmp_path,
        "plan",
        phase="needs_permission",
        child_sessions={"ses_child"},
    )
    run.pending_permissions = {
        "perm_keep": {"id": "perm_keep", "sessionID": "ses_child"}
    }
    c._runs[run.run_id] = run
    c._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    c._list_messages = AsyncMock(return_value=[])  # type: ignore[method-assign]

    async def backend(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        del kwargs
        if path == "/api/session/active":
            return Reply({"data": {"ses_root": {"type": "running"}}})
        if path == "/api/session/ses_root":
            return Reply({"data": {"outcome": None}})
        if path == "/api/session/ses_child":
            return Reply({"data": {"id": "ses_child", "outcome": None}})
        if path == "/api/session/ses_child/permission":
            request = httpx.Request(method, f"http://localhost{path}")
            response = httpx.Response(404, request=request)
            reason = "permission route unavailable"
            raise httpx.HTTPStatusError(reason, request=request, response=response)
        return Reply({"data": []})

    c._request = backend  # type: ignore[method-assign]
    await c._poll(run)
    assert run.phase == "needs_permission"
    assert "perm_keep" in run.pending_permissions
    assert "permissions unavailable" in (run.warning or "")
