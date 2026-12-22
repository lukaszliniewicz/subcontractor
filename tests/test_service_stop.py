"""A real service process stops cleanly while a client holds a stream open."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest

from controller import _free_port  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_REPO = Path(__file__).resolve().parent.parent
# The service needs about 3.5 s: 3 s for the stream, the rest to clean up.
_STOP_LIMIT_S = 20


@contextlib.asynccontextmanager
async def _service(port: int, home: Path) -> AsyncGenerator[asyncio.subprocess.Process]:
    """Run a disposable service that finds no OpenCode and none of the user's data."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OPENCODE_")
    }
    env |= {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "OPENCODE_SUBAGENTS_BIN": str(home / "no-opencode"),
        "OPENCODE_SUBAGENTS_STATE_PATH": str(home / "state" / "runs.sqlite3"),
        "OPENCODE_SUBAGENTS_DASHBOARD_PORT": str(_free_port()),
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_REPO / "server.py"),
        *("--transport", "streamable-http", "--port", str(port)),
        cwd=home,
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


@pytest.mark.asyncio
async def test_open_stream_does_not_hold_up_the_stop(tmp_path: Path) -> None:
    """The service ends the stream, cleans up and exits by itself."""
    port = _free_port()
    # The service deletes this file at the end of its clean-up.
    login_link = tmp_path / "state" / "dashboard.url"
    async with (
        _service(port, tmp_path) as process,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as client,
    ):
        async with asyncio.timeout(30):
            while True:
                assert process.returncode is None, "the service did not start"
                with contextlib.suppress(httpx.ConnectError):
                    await client.get("/")
                    break
                await asyncio.sleep(0.1)
        assert login_link.exists()

        async with client.stream(
            "POST",
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "subscriptions/listen",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "subscriptions/listen",
                "params": {
                    "notifications": {"toolsListChanged": True},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    },
                },
            },
        ) as stream:
            assert stream.status_code == httpx.codes.OK
            # Without a reference to the iterator, the stream would be closed.
            messages = stream.aiter_bytes()
            await anext(messages)

            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), _STOP_LIMIT_S)

        assert process.returncode == -signal.SIGTERM
        assert not login_link.exists()
