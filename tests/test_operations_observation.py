# pyright: reportPrivateUsage=false
"""Shared run operations, operator observation and the state-change signal."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import httpx
import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import OpenCodeController, RunState
from subcontractor.operations import RunOperations
from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path


def _mark_old(db: Path, run_id: str, *, days: int = 8) -> None:
    """Age only a disposable test database's last-update timestamp."""
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE runs SET updated_at = datetime('now', ?) WHERE run_id = ?",
            (f"-{days} days", run_id),
        )


@pytest.mark.asyncio
async def test_invalid_delivery_differs_nowhere_between_layer_and_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The shared layer owns validation; the MCP tool only serialises it."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    controller = OpenCodeController("opencode", "provider/model")
    operations = RunOperations(controller, ProfileStore(tmp_path / "profiles"))
    expected = {"ok": False, "error": "delivery must be steer, queue, or interrupt"}
    assert await operations.message("run_1", "hello", "broadcast") == expected
    assert await server.message_agent("run_1", "hello", "broadcast") == json.dumps(
        expected
    )


@pytest.mark.asyncio
async def test_invalid_permission_response_is_rejected(tmp_path: Path) -> None:
    """Only the three native permission answers may reach the controller."""
    controller = OpenCodeController("opencode", "provider/model")
    operations = RunOperations(controller, ProfileStore(tmp_path / "profiles"))
    assert await operations.respond("run_1", "perm_1", "maybe") == {
        "ok": False,
        "error": "response must be once, always, or reject",
    }


@pytest.mark.asyncio
async def test_cancel_reports_an_unknown_run(tmp_path: Path) -> None:
    """Cancelling never invents a run that the controller does not know."""
    controller = OpenCodeController("opencode", "provider/model")
    operations = RunOperations(controller, ProfileStore(tmp_path / "profiles"))
    result = await operations.cancel("run_missing")
    assert result["ok"] is False
    assert "unknown run_id: run_missing" in str(result["error"])


@pytest.mark.asyncio
async def test_deleted_managed_profile_blocks_a_resumed_message(
    tmp_path: Path,
) -> None:
    """A completed run cannot resurrect a profile that was removed on purpose."""
    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    store.delete("reviewer", expected_revision=1, confirm=True)
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_closed",
        "ses_closed",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    controller._runs[run.run_id] = run
    result = await RunOperations(controller, store).message(
        "run_closed", "continue", "queue"
    )
    assert result["ok"] is False
    assert "removed" in str(result["error"])
    assert store.list_uses() == []


@pytest.mark.asyncio
async def test_failed_dispatch_releases_an_unattached_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reservation that never reached the native session must not leak."""
    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_live", "ses_live", tmp_path, "mcp-reviewer")
    controller._runs[run.run_id] = run

    async def boom(*_args: object, **_kwargs: object) -> dict[str, object]:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(controller, "message", boom)
    result = await RunOperations(controller, store).message(
        "run_live", "hello", "queue"
    )
    assert result == {"ok": False, "error": "RuntimeError: boom"}
    assert store.list_uses() == []


@pytest.mark.asyncio
async def test_mcp_tool_binds_operations_from_current_module_globals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Replacing the module globals after import must change tool behaviour."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_live", "ses_live", tmp_path, "plan")
    controller._runs[run.run_id] = run
    sentinel: dict[str, object] = {"ok": True, "run_id": "run_live", "sentinel": True}

    async def reply(
        run_id: str,
        request_id: str,
        response: str,
        *,
        profile_use: object = None,
    ) -> dict[str, object]:
        assert (run_id, request_id, response) == ("run_live", "perm_1", "once")
        assert profile_use is None
        return sentinel

    monkeypatch.setattr(controller, "reply_permission", reply)
    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(server, "PROFILE_STORE", ProfileStore(tmp_path / "profiles"))
    answer = await server.respond_agent("run_live", "perm_1", "once")
    assert json.loads(answer) == sentinel


def test_observe_reports_an_empty_controller() -> None:
    """A fresh controller is observable and serialisable without any run."""
    controller = OpenCodeController("opencode", "provider/model", max_concurrent_runs=5)
    observation = controller.observe()
    assert json.loads(json.dumps(observation)) == observation
    service = observation["service"]
    assert service["capacity"] == {
        "occupied": 0,
        "launching": 0,
        "max": 5,
        "configured_max": 5,
        "limit_ceiling": 500,
    }
    assert service["opencode"] == {
        "running": False,
        "pid": None,
        "base_url": None,
    }
    assert service["model_policy"] == controller.model_policy.as_dict()
    assert observation["runs"] == []
    assert service["state_generation"] == controller.state_generation
    assert service["closing"] is False
    assert service["monitoring"] is False
    assert service["retention_task_running"] is False


def test_observe_reports_runs_newest_first_with_accurate_counters(
    tmp_path: Path,
) -> None:
    """Capacity counts only occupying phases; counters stay content-free."""
    controller = OpenCodeController("opencode", "provider/model")
    completed = RunState(
        "run_completed",
        "ses_completed",
        tmp_path,
        "plan",
        created_at=100.0,
        phase="completed",
        child_sessions={"child_a", "child_b"},
        activity=[{"seq": 5, "at": 123.5, "type": "tool", "data": {"tool": "read"}}],
        activity_base=5,
        output_base=10,
        result="abcdef",
    )
    running = RunState("run_running", "ses_running", tmp_path, "plan", created_at=200.0)
    waiting = RunState(
        "run_waiting",
        "ses_waiting",
        tmp_path,
        "plan",
        created_at=300.0,
        phase="needs_permission",
        pending_permissions={
            "perm_1": {"id": "perm_1"},
            "perm_2": {"id": "perm_2"},
        },
    )
    unconfirmed = RunState(
        "run_unconfirmed",
        "ses_unconfirmed",
        tmp_path,
        "plan",
        created_at=400.0,
        phase="cancel_unconfirmed",
    )
    for run in (completed, running, waiting, unconfirmed):
        controller._runs[run.run_id] = run

    observation = controller.observe()
    assert observation["service"]["capacity"] == {
        "occupied": 3,
        "launching": 0,
        "max": 8,
        "configured_max": 8,
        "limit_ceiling": 500,
    }
    assert [item["run_id"] for item in observation["runs"]] == [
        "run_unconfirmed",
        "run_waiting",
        "run_running",
        "run_completed",
    ]
    views = {item["run_id"]: item for item in observation["runs"]}
    finished = views["run_completed"]
    assert finished["child_count"] == 2
    assert finished["pending_permission_count"] == 0
    assert finished["activity_cursor"] == 6
    assert finished["last_activity_type"] == "tool"
    assert finished["last_activity_at"] == 123.5
    assert finished["output_chars"] == 16
    assert views["run_waiting"]["pending_permission_count"] == 2
    assert views["run_running"]["activity_cursor"] == 0
    assert views["run_running"]["last_activity_type"] is None
    assert views["run_running"]["last_activity_at"] is None
    assert views["run_running"]["output_chars"] == 0


def test_observe_never_leaks_secrets_or_content(tmp_path: Path) -> None:
    """Credentials, output, activity payloads and permissions stay hidden."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._password = "pw-SENTINEL-123"  # noqa: S105 - test sentinel, not a credential
    controller._base_url = "http://127.0.0.1:1"
    run = RunState(
        "run_secret",
        "ses_secret",
        tmp_path,
        "plan",
        result="OUTPUT-SENTINEL",
        activity=[
            {
                "seq": 0,
                "at": 1.0,
                "type": "prompt",
                "data": {"text": "ACTIVITY-SENTINEL"},
            }
        ],
        pending_permissions={
            "perm": {
                "id": "perm",
                "sessionID": "ses_secret",
                "action": "PERMISSION-SENTINEL",
            }
        },
    )
    controller._runs[run.run_id] = run

    observation = controller.observe()
    serialized = json.dumps(observation)
    assert "pw-SENTINEL-123" not in serialized
    assert "OUTPUT-SENTINEL" not in serialized
    assert "ACTIVITY-SENTINEL" not in serialized
    assert "PERMISSION-SENTINEL" not in serialized
    view = observation["runs"][0]
    assert view["output_chars"] == len("OUTPUT-SENTINEL")
    assert view["pending_permission_count"] == 1
    assert view["last_activity_type"] == "prompt"


@pytest.mark.asyncio
async def test_notify_publishes_exactly_one_generation_increment(
    tmp_path: Path,
) -> None:
    """Publication is independent of whether a durable store is configured."""
    for state_path in (None, tmp_path / "state" / "runs.db"):
        controller = OpenCodeController(
            "opencode", "provider/model", state_path=state_path
        )
        run = RunState("run_1", "ses_1", tmp_path, "plan")
        controller._runs[run.run_id] = run
        generation = controller.state_generation
        controller._notify(run)
        assert controller.state_generation == generation + 1


@pytest.mark.asyncio
async def test_wait_returns_immediately_when_generation_already_advanced() -> None:
    """A stale cursor must not wait for a publication that already happened."""
    controller = OpenCodeController("opencode", "provider/model")
    generation = controller.state_generation
    started = time.monotonic()
    assert await controller.wait_for_state_change(generation - 1, 5) == generation
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_waiter_wakes_promptly_on_a_publication(tmp_path: Path) -> None:
    """A parked observer learns about a publish without polling the clock."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_1", "ses_1", tmp_path, "plan")
    controller._runs[run.run_id] = run
    generation = controller.state_generation
    waiter = asyncio.create_task(controller.wait_for_state_change(generation, 5))
    await asyncio.sleep(0)
    started = time.monotonic()
    controller._notify(run)
    assert await waiter == generation + 1
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_wait_returns_the_unchanged_generation_on_timeout() -> None:
    """A quiet period is a normal timeout, not an error or a fake bump."""
    controller = OpenCodeController("opencode", "provider/model")
    generation = controller.state_generation
    started = time.monotonic()
    assert await controller.wait_for_state_change(generation, 0.05) == generation
    assert time.monotonic() - started >= 0.04


@pytest.mark.parametrize("timeout_s", [-1, math.inf, math.nan])
@pytest.mark.asyncio
async def test_wait_rejects_invalid_timeouts(timeout_s: float) -> None:
    """Negative and non-finite waits are programming errors, not timeouts."""
    controller = OpenCodeController("opencode", "provider/model")
    with pytest.raises(ValueError, match="timeout_s"):
        await controller.wait_for_state_change(controller.state_generation, timeout_s)


@pytest.mark.asyncio
async def test_close_wakes_a_pending_waiter() -> None:
    """Shutdown must reach observers that were parked before it began."""
    controller = OpenCodeController("opencode", "provider/model")
    generation = controller.state_generation
    waiter = asyncio.create_task(controller.wait_for_state_change(generation, 5))
    await asyncio.sleep(0)
    await controller.close()
    assert await asyncio.wait_for(waiter, timeout=1) == generation + 1


@pytest.mark.asyncio
async def test_pruning_a_run_publishes_a_state_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing an expired run is an observable change for waiting observers."""
    db = tmp_path / "state" / "runs.sqlite3"
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=False,
    )
    run = RunState("run_old", "ses_old", tmp_path, "plan", phase="completed")
    controller._runs[run.run_id] = run
    controller._session_to_run[run.session_id] = run.run_id
    controller._persist(run)
    _mark_old(db, run.run_id)

    async def request(method: str, path: str, **_kwargs: object) -> httpx.Response:
        assert method == "GET"
        assert path in {"/api/session", "/api/experimental/job"}
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(controller, "_request", request)
    generation = controller.state_generation
    assert await controller.prune_expired_runs() == 1
    assert controller.state_generation == generation + 1
    assert controller._runs == {}


@pytest.mark.asyncio
async def test_operations_strip_identifiers_and_return_controller_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Success paths pass stripped IDs and untouched text to the controller."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_live", "ses_live", tmp_path, "plan")
    controller._runs[run.run_id] = run
    calls: list[tuple[str, tuple[object, ...]]] = []

    def recorder(name: str) -> Callable[..., Awaitable[dict[str, object]]]:
        async def record(*args: object, **kwargs: object) -> dict[str, object]:
            calls.append((name, (*args, *sorted(kwargs.items()))))
            return {"ok": True, "via": name}

        return record

    for name in ("message", "reply_permission", "cancel", "switch_run_model"):
        monkeypatch.setattr(controller, name, recorder(name))
    operations = RunOperations(controller, ProfileStore(tmp_path / "profiles"))

    assert await operations.message(" run_live ", " hi ", "steer") == {
        "ok": True,
        "via": "message",
    }
    assert await operations.respond(" run_live ", " perm_1 ", "reject") == {
        "ok": True,
        "via": "reply_permission",
    }
    assert await operations.cancel(" run_live ") == {
        "ok": True,
        "via": "cancel",
        "workspace_quiescence": "unverified",
    }
    assert await operations.switch_model(" run_live ", "provider/other") == {
        "ok": True,
        "via": "switch_run_model",
    }
    assert calls == [
        ("message", ("run_live", " hi ", "steer", ("profile_use", None))),
        ("reply_permission", ("run_live", "perm_1", "reject", ("profile_use", None))),
        ("cancel", ("run_live",)),
        ("switch_run_model", ("run_live", "provider/other")),
    ]


@pytest.mark.asyncio
async def test_one_publication_wakes_every_parked_waiter(tmp_path: Path) -> None:
    """Every observer parked on a generation learns about the same publication."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_1", "ses_1", tmp_path, "plan")
    controller._runs[run.run_id] = run
    generation = controller.state_generation
    waiters = [
        asyncio.create_task(controller.wait_for_state_change(generation, 5))
        for _ in range(3)
    ]
    await asyncio.sleep(0)
    controller._notify(run)
    woken = await asyncio.wait_for(asyncio.gather(*waiters), timeout=1)
    assert woken == [generation + 1] * 3


@pytest.mark.asyncio
async def test_stopping_a_backend_publishes_but_an_idle_stop_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend liveness changes are observable; no-op teardown is not a change."""
    controller = OpenCodeController("opencode", "provider/model")
    generation = controller.state_generation
    await controller._stop_server()
    assert controller.state_generation == generation

    # The fake process has no real group to signal.
    def no_signal(*_: object) -> None:
        return None

    monkeypatch.setattr(controller_module, "_signal_group", no_signal)

    async def reaped() -> int:
        return 0

    exited = SimpleNamespace(returncode=0, pid=-1, wait=reaped)
    controller._process = cast("asyncio.subprocess.Process", exited)
    await controller._stop_server()
    assert controller.state_generation == generation + 1
    assert controller.observe()["service"]["opencode"]["running"] is False
