# pyright: reportPrivateUsage=false
"""Opt-in non-inference verification of OpenCode's official delete cascade."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from typing import TYPE_CHECKING

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.state_store import RunStore
from tests.opencode_binary import opencode_binary

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_OPENCODE_RETENTION") != "1",
    reason="requires a disposable native OpenCode daemon",
)
@pytest.mark.asyncio
async def test_native_session_delete_cascades_in_private_opencode_db(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Official DELETE removes root and children without touching global data."""
    envs = {
        "HOME": tmp_path / "home",
        "XDG_DATA_HOME": tmp_path / "xdg_data",
        "XDG_CONFIG_HOME": tmp_path / "xdg_config",
        "XDG_CACHE_HOME": tmp_path / "xdg_cache",
        "XDG_STATE_HOME": tmp_path / "xdg_state",
    }
    for key, folder in envs.items():
        await asyncio.to_thread(folder.mkdir)
        monkeypatch.setenv(key, str(folder))
    workdir = tmp_path / "workspace"
    await asyncio.to_thread(workdir.mkdir)
    mcp_db = tmp_path / "mcp" / "runs.sqlite3"
    c = OpenCodeController(
        opencode_binary(),
        "opencode-go/deepseek-v4.1-flash",
        state_path=mcp_db,
        retention_days=7,
        prune_opencode=True,
        startup_timeout_s=25,
    )
    try:
        await c._ensure_server()
        parent = await c._request(
            "POST",
            "/api/session",
            body={
                "title": "retention-smoke-parent",
                "location": {"directory": str(workdir)},
            },
        )
        root = parent.json()["data"]["id"]
        child_response = await c._request(
            "POST",
            "/api/session",
            body={
                "title": "retention-smoke-child",
                "parentID": root,
                "location": {"directory": str(workdir)},
            },
        )
        child = child_response.json()["data"]["id"]
        assert root != child
        root_info = (await c._request("GET", f"/api/session/{root}")).json()["data"]
        child_info = (await c._request("GET", f"/api/session/{child}")).json()["data"]
        assert root_info["id"] == root
        assert child_info["id"] == child
        assert child_info["parentID"] == root
        assert root_info["location"]["directory"] == str(workdir)
        assert child_info["location"]["directory"] == str(workdir)

        unrelated_response = await c._request(
            "POST",
            "/api/session",
            body={
                "title": "unrelated-session",
                "location": {"directory": str(workdir)},
            },
        )
        unrelated = unrelated_response.json()["data"]["id"]

        data_dir = envs["XDG_DATA_HOME"]
        native_db = data_dir / "opencode" / "opencode.db"
        assert native_db.exists(), "native OpenCode database escaped XDG_DATA_HOME"
        assert str(tmp_path) in str(native_db)

        run = RunState(
            "run_native_cleanup",
            root,
            workdir,
            "plan",
            phase="completed",
            child_sessions={child},
        )
        c._runs[run.run_id] = run
        for sid in run.all_sessions:
            c._session_to_run[sid] = run.run_id
        c._persist(run)
        with sqlite3.connect(mcp_db) as connection:
            connection.execute(
                "UPDATE runs SET updated_at=datetime('now','-8 days') WHERE run_id=?",
                (run.run_id,),
            )
        assert await c.prune_expired_runs() == 1
        assert not RunStore(mcp_db).load_all()
        for sid in (root, child):
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await c._request("GET", f"/api/session/{sid}")
            assert exc.value.response.status_code == 404
        await c._request("GET", f"/api/session/{unrelated}")
        with sqlite3.connect(f"file:{native_db}?mode=ro", uri=True) as connection:
            remaining = connection.execute(
                "SELECT count(*) FROM session_v2 WHERE id = ? OR id = ?",
                (root, child),
            ).fetchone()[0]
            untouched = connection.execute(
                "SELECT count(*) FROM session_v2 WHERE id = ?",
                (unrelated,),
            ).fetchone()[0]
            assert remaining == 0
            assert untouched == 1
    finally:
        await c.close()
