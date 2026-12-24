# pyright: reportPrivateUsage=false
"""Multi-client permission and restart recovery across the real MCP HTTP facade."""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from tests.test_two_client_http import ApiReply, OpenCodeStub, call_tool

if TYPE_CHECKING:
    from pathlib import Path


class PermissionStub(OpenCodeStub):
    """Mutable permission inbox backed by a mock OpenCode session."""

    def __init__(self) -> None:
        """Begin with no blocked sessions."""
        super().__init__()
        self.pending: dict[str, dict[str, Any]] = {}
        self.replies: list[tuple[str, str, str]] = []

    async def request(
        self,
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> ApiReply:
        """Handle permission reads/replies, delegating other endpoints."""
        segments = path.split("/")
        if len(segments) >= 4 and segments[:3] == ["", "api", "session"]:
            session_id = segments[3]
            if method == "GET" and segments[4:] == ["permission"]:
                pending = self.pending.get(session_id)
                return ApiReply({"data": [pending] if pending else []})
            if method == "POST" and len(segments) >= 7 and segments[4] == "permission":
                permission_id = segments[5]
                if segments[6] == "reply":
                    decision = cast("dict[str, Any]", kwargs["body"])["decision"]
                    self.replies.append((session_id, permission_id, str(decision)))
                    self.pending.pop(session_id, None)
                    return ApiReply({"data": {"replied": True}})
        return await super().request(method, path, **kwargs)


@pytest.mark.asyncio
async def test_two_client_permission_reply_and_restart_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Separate clients handle permission requests then recover one durable run."""
    state = tmp_path / "state" / "runs.sqlite3"
    monkeypatch.setenv("OPENCODE_SUBAGENTS_STATE_PATH", str(state))
    server = importlib.import_module("subcontractor.server")
    first = OpenCodeController("opencode", "provider/model", state_path=state)
    backend = PermissionStub()
    monkeypatch.setattr(first, "_ensure_server", AsyncMock())
    monkeypatch.setattr(first, "_request", backend.request)
    monkeypatch.setattr(server, "controller", first)
    # Synthetic provider/model is intentionally isolated from the real host's
    # configured agent models.
    monkeypatch.setattr(
        server,
        "_effective_model_for_agent",
        AsyncMock(return_value="provider/model"),
    )
    monkeypatch.setattr(server, "ALLOWED_ROOTS", [tmp_path])
    project = tmp_path / "workdir"
    await asyncio.to_thread(project.mkdir)
    app = server.mcp.streamable_http_app(
        stateless_http=True, json_response=True, host="testserver"
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client_a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client_b,
    ):
        started = await call_tool(
            client_a,
            "run_agent",
            {"task": "need review", "path": str(project), "wait_s": 0},
            1,
        )
        run_id = cast("str", started["run_id"])
        session_id = cast("str", started["session_id"])
        backend.pending[session_id] = {
            "id": "perm1",
            "sessionID": session_id,
            "action": "read",
        }
        needs = await call_tool(
            client_b, "wait_agent", {"run_id": run_id, "wait_s": 0}, 2
        )
        assert needs["status"] == "needs_permission"
        assert len(needs["permissions"]) == 1
        reply = await call_tool(
            client_a,
            "respond_agent",
            {"run_id": run_id, "request_id": "perm1", "response": "once"},
            3,
        )
        assert reply["ok"] is True
        assert backend.replies == [(session_id, "perm1", "once")]
        inventory = await call_tool(client_b, "list_runs", {}, 4)
        assert inventory["runs"][0]["run_id"] == run_id

        # Simulate MCP service/controller recreation using the identical
        # locked durable store and an OpenCode backend that survived.
        second = OpenCodeController("opencode", "provider/model", state_path=state)
        monkeypatch.setattr(second, "_ensure_server", AsyncMock())
        monkeypatch.setattr(second, "_request", backend.request)
        monkeypatch.setattr(server, "controller", second)
        assert second.list_runs()[0]["run_id"] == run_id
        assert second.get(run_id)["status"] == "interrupted"
        recovered = await call_tool(client_b, "recover_run", {"run_id": run_id}, 5)
        assert recovered["ok"] is True
        assert recovered["session_id"] == session_id
        assert recovered["status"] == "running"
        output = await call_tool(
            client_a, "get_agent_output", {"run_id": run_id, "offset": 0}, 6
        )
        assert "need review" in output["output_text"]
