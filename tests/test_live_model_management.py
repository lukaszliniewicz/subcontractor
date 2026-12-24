# pyright: reportPrivateUsage=false
"""Opt-in native OpenCode model switching and managed-profile reload smoke."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any, cast

import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.model_policy import model_body
from subcontractor.profile_store import ProfileStore
from tests.opencode_binary import opencode_binary

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_OPENCODE_MODELS") != "1",
    reason="uses a disposable native OpenCode server and private config",
)
@pytest.mark.asyncio
async def test_native_switch_model_and_reusable_profile_reload(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The server recognises a managed Markdown profile without restarting."""
    for key, subdir in (
        ("HOME", "home"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
    ):
        folder = tmp_path / subdir
        await asyncio.to_thread(folder.mkdir)
        monkeypatch.setenv(key, str(folder))
    workdir = tmp_path / "workspace"
    await asyncio.to_thread(workdir.mkdir)
    profiles = ProfileStore(tmp_path / "config" / "opencode" / "agent")
    deepseek = "opencode-go/deepseek-v4.1-flash"
    muse = "opencode-go/muse-spark-1.3-contributor"
    c = OpenCodeController(
        opencode_binary(),
        deepseek,
        state_path=tmp_path / "mcp" / "runs.sqlite3",
        allowed_models=[deepseek, muse],
        startup_timeout_s=30,
    )

    async def wait_profile(name: str, *, present: bool = True) -> dict[str, Any] | None:
        for _ in range(60):
            listing = await c.list_agents()
            found = next((p for p in listing if p.get("id") == name), None)
            if (found is not None) == present:
                return found
            await asyncio.sleep(0.15)
        msg = f"profile {name} visibility did not become {present}"
        raise AssertionError(msg)

    try:
        await c._ensure_server()
        models = await c.available_models()
        assert isinstance(models, list)
        created = await c._request(
            "POST",
            "/api/session",
            body={
                "title": "model-switch-native-test",
                "location": {"directory": str(workdir)},
                "agent": "build",
                "model": model_body(deepseek),
            },
        )
        session_id = created.json()["data"]["id"]
        run = RunState(
            "run_model_live",
            session_id,
            workdir,
            "build",
            model=deepseek,
        )
        c._runs[run.run_id] = run
        switched = await c.switch_run_model(run.run_id, muse)
        assert switched["ok"] is True
        native = await c._request("GET", f"/api/session/{session_id}")
        assert native.json()["data"]["model"]["id"] == "muse-spark-1.3-contributor"

        profiles.create(
            "demo-review",
            "Native profile reload demo",
            "Read code, cite exact evidence, and avoid edits.",
            model=muse,
        )
        original = await wait_profile("mcp-demo-review")
        assert original is not None
        assert original["mode"] == "primary"
        assert original["model"]["id"] == "muse-spark-1.3-contributor"
        permissions = original.get("permissions")
        assert isinstance(permissions, list)
        rules = cast("list[dict[str, object]]", permissions)
        assert {
            rule.get("action") for rule in rules if rule.get("effect") == "deny"
        }.issuperset({"edit", "execute", "shell"})
        profiles.update(
            "demo-review",
            expected_revision=1,
            description="Native updated profile",
        )
        for _ in range(60):
            revised = await c.list_agents()
            updated = next(
                (p for p in revised if p.get("id") == "mcp-demo-review"), None
            )
            if updated and updated.get("description") == "Native updated profile":
                break
            await asyncio.sleep(0.15)
        else:
            msg = "native OpenCode did not hot-reload the profile edit"
            raise AssertionError(msg)

        profiles.delete("demo-review", expected_revision=2, confirm=True)
        assert await wait_profile("mcp-demo-review", present=False) is None
        assert not list(workdir.iterdir())
    finally:
        await c.close()


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_OPENCODE_RESUME") != "1",
    reason="needs separately provisioned isolated OpenCode credentials",
)
@pytest.mark.asyncio
async def test_native_resumed_managed_profile_releases_only_after_fresh_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A second native prompt must retain the profile until its own turn ends."""
    for key, subdir in (
        ("HOME", "home"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
    ):
        folder = tmp_path / subdir
        folder.mkdir()
        monkeypatch.setenv(key, str(folder))
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    profiles = ProfileStore(tmp_path / "config" / "opencode" / "agent")
    profiles.create(
        "fence-test",
        "Read-only response profile",
        "Answer very briefly without using tools.",
        model="opencode-go/deepseek-v4.1-flash",
    )
    c = OpenCodeController(
        opencode_binary(),
        "opencode-go/deepseek-v4.1-flash",
        state_path=tmp_path / "mcp" / "runs.sqlite3",
        startup_timeout_s=30,
    )

    async def terminal(run_id: str) -> None:
        for _ in range(40):
            result = await c.wait(run_id, wait_seconds=2, cursor=0)
            if result["status"] == "completed":
                return
            if result["status"] in {"failed", "interrupted", "cancelled"}:
                msg = f"native profile run ended unexpectedly: {result}"
                raise AssertionError(msg)
        msg = f"native managed profile run did not complete: {run_id}"
        raise AssertionError(msg)

    try:
        await c._ensure_server()
        for _ in range(45):
            agents = await c.list_agents()
            if any(agent.get("id") == "mcp-fence-test" for agent in agents):
                break
            await asyncio.sleep(0.2)
        else:
            msg = "OpenCode never loaded the managed fence-test profile"
            raise AssertionError(msg)

        first_use = profiles.reserve_use("fence-test")
        assert first_use is not None
        started = await c.start(
            "Reply with the word FIRST only.",
            workdir,
            "mcp-fence-test",
            0,
            profile_use=first_use,
        )
        run_id = str(started["run_id"])
        await terminal(run_id)
        await c.drain_profile_releases()
        assert profiles.list_uses("fence-test") == []

        another_use = profiles.reserve_use("fence-test")
        assert another_use is not None
        resumed = await c.message(
            run_id,
            "Reply with the word SECOND only.",
            "queue",
            profile_use=another_use,
        )
        assert resumed["ok"] is True
        if resumed["status"] != "completed":
            assert len(profiles.list_uses("fence-test")) >= 1
        await terminal(run_id)
        await c.drain_profile_releases()
        assert profiles.list_uses("fence-test") == []
        run = c._runs[run_id]
        assert run.awaiting_fresh_idle is False
    finally:
        await c.close()
