# pyright: reportPrivateUsage=false, reportUnknownMemberType=false
"""Recovery and orchestration regression tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

if TYPE_CHECKING:
    from pathlib import Path

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState


class FakeResponse:
    """Minimal API response for the OpenCode controller."""

    def __init__(self, data: object) -> None:
        """Remember the API payload."""
        self.data = data

    def json(self) -> object:
        """Return the canned response."""
        return self.data


def make_controller(path: Path) -> OpenCodeController:
    """Create an isolated durable controller."""
    return OpenCodeController("opencode", "provider/model", state_path=path)


def test_restart_restores_run_identity_and_activity(tmp_path: Path) -> None:
    """Run IDs must remain valid across controller lifetimes."""
    db = tmp_path / "state" / "runs.db"
    old = make_controller(db)
    run = RunState("run_a", "session_a", tmp_path, "plan")
    old._runs[run.run_id] = run
    old._record(run, "run.started")
    old._notify(run)
    fresh = make_controller(db)
    assert fresh.list_runs()[0]["run_id"] == "run_a"
    assert fresh.get("run_a", cursor=0)["activity"][0]["type"] == "run.started"
    assert fresh._session_to_run["session_a"] == "run_a"
    assert db.stat().st_mode & 0o777 == 0o600


def test_activity_history_retains_absolute_cursors(tmp_path: Path) -> None:
    """Old cursors must report a gap instead of silently replaying new events."""
    controller = make_controller(tmp_path / "runs.db")
    run = RunState("run_a", "session_a", tmp_path, "plan")
    for index in range(510):
        controller._record(run, "step", {"n": index})
    result = controller._snapshot(run, 0)
    assert result["cursor"] == 40
    assert result["activity_gap"] is True
    assert result["activity_more"] is True
    assert result["activity"][-1]["seq"] == 39
    assert run.activity_base == 10


@pytest.mark.asyncio
async def test_recursive_children_and_permissions(tmp_path: Path) -> None:
    """Deep descendants are discoverable even if absent from the root listing."""
    controller = make_controller(tmp_path / "runs.db")
    run = RunState("run_deep", "root", tmp_path, "plan")

    async def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method
        if url == "/api/session":
            parent = kwargs["params"]["parentID"]
            data = {"root": [{"id": "child"}], "child": [{"id": "grandchild"}]}
            return FakeResponse({"data": data.get(parent, [])})
        return FakeResponse({"data": []})

    controller._request = fake_request  # type: ignore[method-assign]
    await controller._refresh_children(run)
    assert run.child_sessions == {"child", "grandchild"}
    assert controller._session_to_run["grandchild"] == "run_deep"


@pytest.mark.asyncio
async def test_cancel_reports_failed_interrupt(tmp_path: Path) -> None:
    """A failed child interruption must not be reported as successful cancellation."""
    controller = make_controller(tmp_path / "runs.db")
    run = RunState("run_cancel", "root", tmp_path, "plan", child_sessions={"child"})
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock()  # type: ignore[method-assign]

    async def fail_child(session_id: str) -> bool:
        if session_id == "child":
            request = httpx.Request("POST", "http://localhost/interrupt")
            message = "cannot connect"
            raise httpx.ConnectError(message, request=request)
        return True

    controller._interrupt_session = fail_child  # type: ignore[method-assign]
    controller._request = AsyncMock(return_value=FakeResponse({"data": []}))  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["ok"] is False
    assert result["status"] == "cancel_unconfirmed"
    assert "child" in result["errors"]
    assert run.phase == "cancel_unconfirmed"
