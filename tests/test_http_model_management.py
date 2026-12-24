# pyright: reportPrivateUsage=false
"""Two independent MCP HTTP clients managing model policy and reusable profiles."""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from subcontractor.profile_store import ProfileStore
from tests.test_two_client_http import ApiReply, call_tool

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_two_clients_choose_models_manage_profiles_and_detect_races(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both clients share one policy while old revisions fail without mutation."""
    db = tmp_path / "data" / "runs.sqlite3"
    workdir = tmp_path / "workspace"
    await asyncio.to_thread(workdir.mkdir)
    native_dir = tmp_path / "opencode" / "agent"
    profile_store = ProfileStore(native_dir)
    deepseek = "provider/deepseek"
    muse = "provider/muse"
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "mock" / "server.db")
    )
    server = importlib.import_module("subcontractor.server")
    controller = OpenCodeController(
        "opencode",
        deepseek,
        state_path=db,
        allowed_models=[deepseek, muse],
        model_ceiling=[deepseek, muse],
    )
    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(server, "PROFILE_STORE", profile_store)
    monkeypatch.setattr(server, "OPENCODE_AGENT_DIRS", (native_dir,))
    monkeypatch.setattr(server, "OPENCODE_CONFIG", tmp_path / "unconfigured.json")
    monkeypatch.setattr(
        server, "OPENCODE_CONFIG_JSONC", tmp_path / "unconfigured.jsonc"
    )
    monkeypatch.setattr(server, "ALLOWED_ROOTS", [tmp_path])
    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    outbound: list[tuple[str, str, dict[str, Any]]] = []

    async def backend(method: str, path: str, **kwargs: Any) -> ApiReply:  # noqa: ANN401
        outbound.append((method, path, kwargs))
        if method == "GET" and path == "/api/model":
            return ApiReply(
                {
                    "data": [
                        {"id": "deepseek", "providerID": "provider", "enabled": True},
                        {"id": "muse", "providerID": "provider", "enabled": True},
                    ]
                }
            )
        if method == "GET" and path == "/api/agent":
            return ApiReply({"data": []})
        if method == "POST" and path == "/api/session":
            return ApiReply({"data": {"id": "ses_managed"}})
        if method == "POST" and path == "/api/session/ses_managed/prompt":
            return ApiReply({"data": {"accepted": True}})
        if method == "POST" and path == "/api/session/ses_managed/model":
            return ApiReply({"data": None})
        msg = f"unexpected native request {method} {path}"
        raise AssertionError(msg)

    monkeypatch.setattr(controller, "_request", backend)
    app = server.mcp.streamable_http_app(
        stateless_http=True, json_response=True, host="testserver"
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            timeout=20,
        ) as client_a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            timeout=20,
        ) as client_b,
    ):
        initial = await call_tool(client_a, "list_models", {}, 1)
        assert initial["default_model"] == deepseek
        assert initial["available_count"] == 2
        modified = await call_tool(
            client_a,
            "configure_models",
            {"default_model": muse, "expected_revision": 0},
            2,
        )
        assert modified["ok"] is True
        assert modified["revision"] == 1
        stale = await call_tool(
            client_b,
            "configure_models",
            {"default_model": deepseek, "expected_revision": 0},
            3,
        )
        assert stale["ok"] is False
        assert "stale" in stale["error"]

        created = await call_tool(
            client_a,
            "create_profile",
            {
                "name": "reviewer",
                "description": "Evidence-based review",
                "instructions": "Analyse code, cite findings, avoid edits.",
                "model": muse,
                "read_only": True,
            },
            4,
        )
        assert created["ok"] is True
        assert created["name"] == "mcp-reviewer"
        registry = await call_tool(client_b, "list_agents", {}, 5)
        configured = next(a for a in registry["agents"] if a["name"] == "mcp-reviewer")
        assert configured["configured_model"] == muse
        assert configured["effective_model"] == muse
        assert configured["managed"] is True
        assert configured["launchable"] is True

        running = await call_tool(
            client_a,
            "run_agent",
            {
                "task": "Review code",
                "path": str(workdir),
                "agent": "mcp-reviewer",
                "wait_s": 0,
            },
            6,
        )
        assert running["ok"] is True
        assert running["model"] == muse
        assert next(
            data
            for method, path, data in outbound
            if method == "POST" and path == "/api/session"
        )["body"]["model"] == {"providerID": "provider", "id": "muse"}

        switched = await call_tool(
            client_b,
            "switch_agent_model",
            {"run_id": running["run_id"], "model": deepseek},
            7,
        )
        assert switched["ok"] is True
        assert switched["next_turn_only"] is True
        assert next(
            data
            for method, path, data in outbound
            if method == "POST" and path == "/api/session/ses_managed/model"
        )["body"]["model"] == {"providerID": "provider", "id": "deepseek"}

        blocked = await call_tool(
            client_b,
            "delete_profile",
            {"name": "reviewer", "expected_revision": 1, "confirm": True},
            8,
        )
        assert blocked["ok"] is False
        assert "active" in blocked["error"]
        controller._runs[running["run_id"]].phase = "completed"
        controller._notify(controller._runs[running["run_id"]])
        await controller.drain_profile_releases()
        deleted = await call_tool(
            client_b,
            "delete_profile",
            {"name": "reviewer", "expected_revision": 1, "confirm": True},
            9,
        )
        assert deleted.get("ok") is True, deleted
        assert deleted["deleted"] is True
        assert not (native_dir / "mcp-reviewer.md").exists()

    reloaded = OpenCodeController(
        "opencode",
        deepseek,
        state_path=db,
        allowed_models=[deepseek],
        model_ceiling=[deepseek, muse],
    )
    assert reloaded.model_policy.default == muse
    assert reloaded.model_policy.revision == 1
    assert reloaded.get(running["run_id"])["model"] == deepseek
