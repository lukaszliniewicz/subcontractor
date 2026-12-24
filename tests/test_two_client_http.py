# pyright: reportPrivateUsage=false
"""Exercise stateless MCP tools through two separate HTTP clients."""

from __future__ import annotations

import asyncio
import importlib
import json
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController

if TYPE_CHECKING:
    from pathlib import Path


class ApiReply:
    """Mock an httpx response without bypassing MCP's HTTP transport."""

    def __init__(self, payload: object) -> None:
        """Remember one API envelope."""
        self.payload = payload

    def json(self) -> object:
        """Return the API envelope."""
        return self.payload


class OpenCodeStub:
    """Minimal stable OpenCode session backend with independent per-run state."""

    def __init__(self) -> None:
        """Create an empty backend and a request ledger."""
        self.sessions: dict[str, dict[str, str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.counter = 0

    async def request(  # noqa: PLR0911 - compact fake endpoint router
        self,
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> ApiReply:
        """Simulate OpenCode v2's session/prompt/status endpoints."""
        self.calls.append((method, path))
        if method == "POST" and path == "/api/session":
            self.counter += 1
            session_id = f"ses_{self.counter}"
            self.sessions[session_id] = {
                "title": str(kwargs["body"]["title"]),
                "phase": "created",
            }
            return ApiReply({"data": {"id": session_id}})
        if method == "GET" and path == "/api/session/active":
            return ApiReply(
                {
                    "data": {
                        sid: "busy"
                        for sid, state in self.sessions.items()
                        if state["phase"] == "running"
                    }
                }
            )
        if method == "GET" and path in {"/api/session", "/api/experimental/job"}:
            return ApiReply({"data": [], "cursor": {"next": None}})
        parts = path.split("/")
        if len(parts) >= 4 and parts[:3] == ["", "api", "session"]:
            session_id = parts[3]
            session = self.sessions[session_id]
            tail = parts[4:]
            if method == "POST" and tail == ["prompt"]:
                session["phase"] = "running"
                return ApiReply({"data": {"accepted": True}})
            if method == "POST" and tail == ["interrupt"]:
                session["phase"] = "interrupted"
                return ApiReply({"data": {"interrupted": True}})
            if method == "GET" and not tail:
                outcome = "interrupted" if session["phase"] == "interrupted" else None
                return ApiReply({"data": {"outcome": outcome}})
            if method == "GET" and tail in (["permission"], ["inbox"]):
                return ApiReply({"data": []})
            if method == "GET" and tail == ["message"]:
                return ApiReply(
                    {
                        "data": [
                            {
                                "id": f"msg_{session_id}",
                                "type": "assistant",
                                "content": [{"type": "text", "text": session["title"]}],
                            }
                        ],
                        "cursor": {"next": None},
                    }
                )
        msg = f"Unexpected backend request: {method} {path}"
        raise AssertionError(msg)


async def call_tool(
    client: httpx.AsyncClient, name: str, args: dict[str, Any], request_id: int
) -> dict[str, Any]:
    """Invoke a real MCP JSON-RPC tools/call exchange over stateless HTTP."""
    response = await client.post(
        "/mcp",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
        },
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": args,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        },
    )
    assert response.status_code == 200, response.text
    payload: object = response.json()
    parsed = cast("dict[str, Any]", payload)
    result = cast("dict[str, Any]", parsed["result"])
    assert result["isError"] is False
    content = cast("list[dict[str, Any]]", result["content"])
    return cast("dict[str, Any]", json.loads(content[0]["text"]))


@pytest.mark.asyncio
async def test_two_clients_share_runs_without_cross_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two distinct HTTP clients start, inspect and cancel independent runs."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "imports" / "runs.db")
    )
    server = importlib.import_module("subcontractor.server")
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "test" / "runs.db"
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
    project = tmp_path / "project"
    await asyncio.to_thread(project.mkdir)

    app = server.mcp.streamable_http_app(
        stateless_http=True, json_response=True, host="testserver"
    )
    async with app.router.lifespan_context(app):
        transport_a = httpx.ASGITransport(app=app)
        transport_b = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(
                transport=transport_a, base_url="http://testserver"
            ) as client_a,
            httpx.AsyncClient(
                transport=transport_b, base_url="http://testserver"
            ) as client_b,
        ):
            run_a, run_b = await asyncio.gather(
                call_tool(
                    client_a,
                    "run_agent",
                    {"task": "agent A", "path": str(project), "wait_s": 0},
                    1,
                ),
                call_tool(
                    client_b,
                    "run_agent",
                    {"task": "agent B", "path": str(project), "wait_s": 0},
                    1,
                ),
            )
            assert run_a["ok"] is True
            assert run_b["ok"] is True
            assert run_a["run_id"] != run_b["run_id"]
            inventory = await call_tool(client_b, "list_runs", {}, 2)
            assert {r["run_id"] for r in inventory["runs"]} == {
                run_a["run_id"],
                run_b["run_id"],
            }
            # Both clients can follow the same run with their own activity cursor.
            same_a, same_b = await asyncio.gather(
                call_tool(
                    client_a,
                    "wait_agent",
                    {
                        "run_id": run_a["run_id"],
                        "wait_s": 0,
                        "cursor": 0,
                    },
                    3,
                ),
                call_tool(
                    client_b,
                    "wait_agent",
                    {
                        "run_id": run_a["run_id"],
                        "wait_s": 0,
                        "cursor": 0,
                    },
                    3,
                ),
            )
            assert same_a["cursor"] == same_b["cursor"]
            assert same_a["activity"] == same_b["activity"]
            assert same_a["status"] == same_b["status"] == "running"
            # Client A continues from its own cursor while B deliberately
            # starts over. Reading from A must not consume B's activity.
            sent = await call_tool(
                client_a,
                "message_agent",
                {
                    "run_id": run_a["run_id"],
                    "message": "continue independently",
                    "delivery": "queue",
                },
                7,
            )
            assert sent["ok"] is True
            from_a, from_b = await asyncio.gather(
                call_tool(
                    client_a,
                    "wait_agent",
                    {
                        "run_id": run_a["run_id"],
                        "wait_s": 0,
                        "cursor": same_a["cursor"],
                    },
                    8,
                ),
                call_tool(
                    client_b,
                    "wait_agent",
                    {"run_id": run_a["run_id"], "wait_s": 0, "cursor": 0},
                    9,
                ),
            )
            assert from_a["activity"]
            assert len(from_b["activity"]) > len(from_a["activity"])
            assert from_a["cursor"] == from_b["cursor"]
            assert from_a["activity"][0]["type"] == "message.queue"
            stop = await call_tool(
                client_b, "cancel_agent", {"run_id": run_b["run_id"]}, 4
            )
            assert stop["status"] == "cancelled"
            untouched = await call_tool(
                client_a, "wait_agent", {"run_id": run_a["run_id"], "wait_s": 0}, 5
            )
            assert untouched["status"] == "running"
            output = await call_tool(
                client_b,
                "get_agent_output",
                {"run_id": run_a["run_id"], "offset": 0},
                6,
            )
            assert "agent A" in output["output_text"]
            assert backend.sessions[run_a["session_id"]]["phase"] == "running"
            assert backend.sessions[run_b["session_id"]]["phase"] == "interrupted"
