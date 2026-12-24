# pyright: reportPrivateUsage=false
"""Concurrent HTTP-client admission and cancellation-load regression tests."""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from tests.test_two_client_http import OpenCodeStub, call_tool

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_twenty_concurrent_roots_share_one_bounded_controller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Many client sessions never overbook the root limit or cancel neighbours."""
    state = tmp_path / "state" / "runs.sqlite3"
    monkeypatch.setenv("OPENCODE_SUBAGENTS_STATE_PATH", str(state))
    server = importlib.import_module("subcontractor.server")
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        max_concurrent_runs=20,
        state_path=state,
    )
    backend = OpenCodeStub()
    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", backend.request)
    monkeypatch.setattr(server, "controller", controller)
    # This HTTP test uses a synthetic provider/model, not the operator's
    # global OpenCode profile configuration.
    monkeypatch.setattr(
        server,
        "_effective_model_for_agent",
        AsyncMock(return_value="provider/model"),
    )
    monkeypatch.setattr(server, "ALLOWED_ROOTS", [tmp_path])
    project = tmp_path / "workdir"
    await asyncio.to_thread(project.mkdir)
    app = server.mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="testserver",
    )
    async with app.router.lifespan_context(app):
        clients = [
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                timeout=30,
            )
            for _ in range(4)
        ]
        try:

            async def launch(index: int) -> dict[str, Any]:
                return await call_tool(
                    clients[index % len(clients)],
                    "run_agent",
                    {
                        "task": f"parallel_{index}",
                        "path": str(project),
                        "wait_s": 0,
                    },
                    index + 1,
                )

            attempts = await asyncio.wait_for(
                asyncio.gather(*(launch(n) for n in range(24))),
                timeout=20,
            )
            admitted = [r for r in attempts if r["ok"]]
            refused = [r for r in attempts if not r["ok"]]
            assert len(admitted) == 20
            assert len(refused) == 4
            assert all("maximum concurrent" in r["error"] for r in refused)
            assert len({r["run_id"] for r in admitted}) == 20
            assert len(backend.sessions) == 20
            assert controller._launching == 0

            # Concurrently cancel five disjoint runs from different clients.
            to_cancel = admitted[:5]
            stops = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        call_tool(
                            clients[index % len(clients)],
                            "cancel_agent",
                            {"run_id": run["run_id"]},
                            100 + index,
                        )
                        for index, run in enumerate(to_cancel)
                    )
                ),
                timeout=20,
            )
            assert all(stop["status"] == "cancelled" for stop in stops)
            replenished = await asyncio.wait_for(
                asyncio.gather(*(launch(n + 24) for n in range(5))),
                timeout=20,
            )
            assert all(run["ok"] for run in replenished)
            assert len(backend.sessions) == 25
            survivor = admitted[10]
            checked = await call_tool(
                clients[0],
                "wait_agent",
                {"run_id": survivor["run_id"], "wait_s": 0},
                200,
            )
            assert checked["status"] == "running"
            assert (
                backend.sessions[cast("str", survivor["session_id"])]["phase"]
                == "running"
            )
            assert controller._launching == 0
        finally:
            await asyncio.gather(*(client.aclose() for client in clients))
