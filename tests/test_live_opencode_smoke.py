# pyright: reportPrivateUsage=false
"""Opt-in real OpenCode inference smoke with disposable MCP and state.

Run only with RUN_LIVE_OPENCODE_SMOKE=1. Uses two short inference calls,
an independent OpenCode daemon, and two independent HTTPX MCP clients.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from tests.test_two_client_http import call_tool

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_OPENCODE_SMOKE") != "1",
    reason="live model calls are opt-in",
)
@pytest.mark.asyncio
async def test_two_clients_with_real_opencode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Launch tiny plan-agent prompts through MCP using a real OpenCode process."""
    state_path = tmp_path / "state" / "runs.sqlite3"
    workdir = tmp_path / "workspace"
    await asyncio.to_thread(workdir.mkdir)
    monkeypatch.setenv("OPENCODE_SUBAGENTS_STATE_PATH", str(state_path))
    server = importlib.import_module("subcontractor.server")
    real = OpenCodeController(
        server.OPENCODE_BIN,
        server.PINNED_MODEL,
        state_path=state_path,
        startup_timeout_s=35,
        max_concurrent_runs=4,
    )
    monkeypatch.setattr(server, "controller", real)
    monkeypatch.setattr(server, "ALLOWED_ROOTS", [tmp_path])
    app = server.mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="testserver",
    )
    statuses: dict[str, dict[str, Any]] = {}
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                timeout=45,
            ) as client_a,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                timeout=45,
            ) as client_b,
        ):
            # No tool use, filesystem access, edits, or commands are needed.
            starts = await asyncio.gather(
                call_tool(
                    client_a,
                    "run_agent",
                    {
                        "task": "Reply with exactly RELEASE_SMOKE_A. Use no tools.",
                        "path": str(workdir),
                        "agent": "plan",
                        "wait_s": 0,
                    },
                    1,
                ),
                call_tool(
                    client_b,
                    "run_agent",
                    {
                        "task": "Reply with exactly RELEASE_SMOKE_B. Use no tools.",
                        "path": str(workdir),
                        "agent": "plan",
                        "wait_s": 0,
                    },
                    1,
                ),
            )
            assert all(start["ok"] for start in starts)
            assert starts[0]["run_id"] != starts[1]["run_id"]
            clients = (client_a, client_b)
            for index, start in enumerate(starts):
                statuses[cast("str", start["run_id"])] = start
                print("LIVE_STARTED", index, start["run_id"], start["status"])  # noqa: T201
            for round_index in range(6):
                if all(
                    state["status"] not in {"running", "needs_permission"}
                    for state in statuses.values()
                ):
                    break
                await asyncio.sleep(1)
                for index, (client, start) in enumerate(
                    zip(clients, starts, strict=True)
                ):
                    run_id = cast("str", start["run_id"])
                    if statuses[run_id]["status"] != "running":
                        continue
                    statuses[run_id] = await call_tool(
                        client,
                        "wait_agent",
                        {"run_id": run_id, "wait_s": 7},
                        10 + round_index * 2 + index,
                    )
                    state = statuses[run_id]
                    print(  # noqa: T201
                        "LIVE_POLL",
                        index,
                        state["status"],
                        len(state.get("output_text", "")),
                    )
            for index, start in enumerate(starts):
                state = statuses[cast("str", start["run_id"])]
                text = cast("str", state.get("output_text", ""))
                print("LIVE_FINAL", index, state["status"], text[-150:])  # noqa: T201
                assert state["status"] == "completed", state
                expected = f"RELEASE_SMOKE_{'AB'[index]}"
                assert expected in text
            assert not list(workdir.iterdir()), "Agent created unexpected workdir files"
    finally:
        for run_id, state in statuses.items():
            if state["status"] in {"running", "needs_permission", "cancel_unconfirmed"}:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(real.cancel(run_id), timeout=10)
        await real.close()
