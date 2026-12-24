# pyright: reportPrivateUsage=false
"""The operator-adjustable run limit and the dashboard sign-in link tool."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from subcontractor.controller import MAX_RUN_LIMIT, OpenCodeController
from subcontractor.operations import RunOperations
from subcontractor.profile_store import ProfileStore
from tests.test_dashboard import _app, _client, _control_headers, _keeper, _login

if TYPE_CHECKING:
    from pathlib import Path


def _controller(tmp_path: Path, limit: int = 8) -> OpenCodeController:
    return OpenCodeController(
        "opencode",
        "provider/model",
        state_path=tmp_path / "state" / "runs.db",
        max_concurrent_runs=limit,
    )


@pytest.mark.asyncio
async def test_a_saved_run_limit_outlasts_a_restart(tmp_path: Path) -> None:
    """The operator's limit replaces the configured one until changed again."""
    controller = _controller(tmp_path)
    result = await controller.set_run_limit(25)
    assert result["ok"] is True
    assert result["changed"] is True
    assert controller.max_concurrent_runs == 25
    assert controller.observe()["service"]["capacity"]["max"] == 25

    restarted = _controller(tmp_path)
    assert restarted.max_concurrent_runs == 25
    assert restarted.service_settings()["configured_max_concurrent_runs"] == 8
    again = await restarted.set_run_limit(25)
    assert again["changed"] is False


@pytest.mark.parametrize("value", [0, MAX_RUN_LIMIT + 1, -3, 2.0, "5", True, None])
@pytest.mark.asyncio
async def test_unusable_run_limits_are_refused(tmp_path: Path, value: object) -> None:
    """Only whole numbers within bounds are accepted, and nothing is saved."""
    controller = _controller(tmp_path)
    result = await controller.set_run_limit(value)
    assert result["ok"] is False
    assert controller.max_concurrent_runs == 8
    assert _controller(tmp_path).max_concurrent_runs == 8


@pytest.mark.asyncio
async def test_a_lower_limit_refuses_new_launches_only(tmp_path: Path) -> None:
    """Lowering the limit below the active count holds back the next launch."""
    controller = _controller(tmp_path)
    await controller.set_run_limit(1)
    controller._launching = 1
    with pytest.raises(RuntimeError, match="maximum concurrent runs"):
        await controller._reserve_capacity()


@pytest.mark.asyncio
async def test_the_dashboard_changes_the_run_limit(tmp_path: Path) -> None:
    """A signed-in operator sets the limit; a bad value is a 400."""
    controller = _controller(tmp_path)
    operations = RunOperations(controller, ProfileStore(tmp_path / "agents"))
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        anonymous = await client.post(
            "/api/service/limit",
            json={"max_concurrent_runs": 3},
            headers=_control_headers(),
        )
        assert anonymous.status_code == 401
        await _login(client, keeper)
        applied = await client.post(
            "/api/service/limit",
            json={"max_concurrent_runs": 3},
            headers=_control_headers(),
        )
        refused = await client.post(
            "/api/service/limit",
            json={"max_concurrent_runs": "lots"},
            headers=_control_headers(),
        )
    assert applied.status_code == 200
    assert cast("dict[str, Any]", applied.json())["max_concurrent_runs"] == 3
    assert refused.status_code == 400
    assert controller.max_concurrent_runs == 3


@pytest.mark.asyncio
async def test_configure_service_reads_and_sets_the_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The MCP tool reads with no arguments and saves a new limit."""
    from subcontractor import server  # noqa: PLC0415

    controller = _controller(tmp_path)
    monkeypatch.setattr(server, "controller", controller)
    read = json.loads(await server.configure_service())
    assert read["max_concurrent_runs"] == 8
    changed = json.loads(await server.configure_service(max_concurrent_runs=12))
    assert changed["ok"] is True
    assert controller.max_concurrent_runs == 12
    refused = json.loads(await server.configure_service(max_concurrent_runs=0))
    assert refused["ok"] is False


@pytest.mark.asyncio
async def test_open_dashboard_returns_a_working_single_use_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The tool's link signs a browser in once; with no dashboard it explains."""
    from subcontractor import server  # noqa: PLC0415

    monkeypatch.setattr(server, "_dashboard", None)
    off = json.loads(await server.open_dashboard())
    assert off["ok"] is False
    assert "OPENCODE_SUBAGENTS_DASHBOARD_PORT" in off["error"]

    keeper = _keeper(tmp_path)

    running = SimpleNamespace(url="http://subagents.localhost:8099/", keeper=keeper)
    monkeypatch.setattr(server, "_dashboard", running)
    result = json.loads(await server.open_dashboard())
    assert result["ok"] is True
    login_url = str(result["login_url"])
    nonce = parse_qs(urlsplit(login_url).query)["nonce"][0]
    assert keeper.redeem(nonce) is not None
    assert keeper.redeem(nonce) is None
