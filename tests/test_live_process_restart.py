# pyright: reportPrivateUsage=false
"""Opt-in isolated MCP process restart and persisted-output smoke test."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from subcontractor.controller import _free_port
from tests.test_two_client_http import call_tool

if TYPE_CHECKING:
    from asyncio.subprocess import Process


async def _launch(
    repo: Path,
    env: dict[str, str],
    port: int,
) -> Process:
    """Start a disposable MCP service in its own Unix process group."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "subcontractor",
        "serve",
        "--transport",
        "streamable-http",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        cwd=repo,
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def _wait_ready(client: httpx.AsyncClient, proc: Process) -> None:
    """Wait for the MCP tools endpoint to be fully available."""
    for _ in range(100):
        if proc.returncode is not None:
            msg = f"Disposable MCP process exited: {proc.returncode}"
            raise RuntimeError(msg)
        try:
            response = await call_tool(client, "list_runs", {}, 900)
        except (httpx.ConnectError, httpx.TimeoutException):
            await asyncio.sleep(0.15)
            continue
        assert response["ok"] is True
        return
    msg = "Disposable MCP did not become ready"
    raise TimeoutError(msg)


async def _stop_group(proc: Process) -> None:
    """Stop only the test-created process group, including its OpenCode child."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=8)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


def _repo_path() -> Path:
    """Resolve the test repository outside the asynchronous test body."""
    return Path(__file__).resolve().parent.parent


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_OPENCODE_SMOKE") != "1",
    reason="real OpenCode and ephemeral service processes are opt-in",
)
@pytest.mark.asyncio
async def test_two_processes_recover_completed_agent(
    tmp_path: Path,
) -> None:
    """A second MCP process recovers the finished output of the first."""
    repo = _repo_path()
    workspace = tmp_path / "workdir"
    await asyncio.to_thread(workspace.mkdir)
    state = tmp_path / "state" / "runs.sqlite3"
    env = {
        **os.environ,
        "OPENCODE_SUBAGENTS_STATE_PATH": str(state),
        "OPENCODE_SUBAGENTS_ALLOWED_ROOTS": str(tmp_path),
        "OPENCODE_SUBAGENTS_MAX_CONCURRENT_RUNS": "2",
    }
    port1 = _free_port()
    process1 = await _launch(repo, env, port1)
    saved: dict[str, Any] = {}
    try:
        async with (
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port1}",
                timeout=45,
            ) as client_a,
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port1}",
                timeout=45,
            ) as client_b,
        ):
            await _wait_ready(client_a, process1)
            saved = await call_tool(
                client_a,
                "run_agent",
                {
                    "task": "Reply exactly PROCESS_RESTART_OK. Use no tools.",
                    "path": str(workspace),
                    "agent": "plan",
                    "wait_s": 0,
                },
                1,
            )
            assert saved["ok"] is True
            for poll_no in range(9):
                if saved["status"] != "running":
                    break
                await asyncio.sleep(1)
                saved = await call_tool(
                    client_b,
                    "wait_agent",
                    {"run_id": saved["run_id"], "wait_s": 6},
                    2 + poll_no,
                )
            assert saved["status"] == "completed", saved
            assert "PROCESS_RESTART_OK" in saved["output_text"]
            stable_id = cast("str", saved["run_id"])
            initial_output = cast("str", saved["output_text"])
    finally:
        await _stop_group(process1)

    port2 = _free_port()
    process2 = await _launch(repo, env, port2)
    try:
        async with (
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port2}",
                timeout=30,
            ) as client_a,
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port2}",
                timeout=30,
            ) as client_b,
        ):
            await _wait_ready(client_b, process2)
            inventory = await call_tool(client_b, "list_runs", {}, 101)
            assert stable_id in {item["run_id"] for item in inventory["runs"]}
            recovered = await call_tool(
                client_a,
                "recover_run",
                {"run_id": stable_id},
                102,
            )
            assert recovered["status"] == "completed", recovered
            assert "PROCESS_RESTART_OK" in recovered["output_text"]
            output = await call_tool(
                client_b,
                "get_agent_output",
                {"run_id": stable_id, "offset": 0},
                103,
            )
            assert output["output_text"] == initial_output
            assert not list(workspace.iterdir())
    finally:
        await _stop_group(process2)


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_OPENCODE_SMOKE") != "1",
    reason="real OpenCode and ephemeral service processes are opt-in",
)
@pytest.mark.asyncio
async def test_unpolled_agent_is_finalised_and_persisted_by_background_monitor(
    tmp_path: Path,
) -> None:
    """A real run finishes after client disconnect with no further MCP polls."""
    import sqlite3  # noqa: PLC0415 - read-only inspection of disposable state

    repo = _repo_path()
    workspace = tmp_path / "no_client_workdir"
    await asyncio.to_thread(workspace.mkdir)
    state = tmp_path / "unwatched" / "runs.sqlite3"
    env = {
        **os.environ,
        "OPENCODE_SUBAGENTS_STATE_PATH": str(state),
        "OPENCODE_SUBAGENTS_ALLOWED_ROOTS": str(tmp_path),
        "OPENCODE_SUBAGENTS_MONITOR_INTERVAL_S": "0.6",
        "OPENCODE_SUBAGENTS_MAX_CONCURRENT_RUNS": "2",
    }
    port = _free_port()
    proc = await _launch(repo, env, port)

    def disk_phase(run_id: str) -> str | None:
        if not state.exists():
            return None
        try:
            with sqlite3.connect(f"file:{state}?mode=ro", uri=True) as db:
                row = db.execute(
                    "SELECT json_extract(payload, '$.phase') "
                    "FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
        except sqlite3.OperationalError:
            return None
        return str(row[0]) if row else None

    run_id: str | None = None
    try:
        # The launching HTTP client disconnects as soon as the run ID exists.
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=45
        ) as client_a:
            await _wait_ready(client_a, proc)
            started = await call_tool(
                client_a,
                "run_agent",
                {
                    "task": "Reply exactly UNPOLLED_MONITOR_OK. Do not use tools.",
                    "path": str(workspace),
                    "agent": "plan",
                    "wait_s": 0,
                },
                1,
            )
            assert started["ok"] is True
            assert started["status"] == "running"
            run_id = cast("str", started["run_id"])

        # No MCP interaction until the raw SQLite phase has changed.
        async with asyncio.timeout(65):
            while await asyncio.to_thread(disk_phase, run_id) != "completed":
                if proc.returncode is not None:
                    msg = "Disposable server exited before monitoring completed"
                    raise AssertionError(msg)
                await asyncio.sleep(0.4)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=30
        ) as client_b:
            inventory = await call_tool(client_b, "list_runs", {}, 10)
            by_id = {item["run_id"]: item for item in inventory["runs"]}
            assert by_id[run_id]["status"] == "completed"
            output = await call_tool(
                client_b,
                "get_agent_output",
                {"run_id": run_id, "offset": 0},
                11,
            )
            assert "UNPOLLED_MONITOR_OK" in output["output_text"]
            assert not list(workspace.iterdir())
    finally:
        await _stop_group(proc)
