"""A ``codex app-server`` process and the JSON-RPC connection to it.

Codex speaks JSON-RPC over the process's standard streams, one message per
line, and also sends requests of its own (approvals). Failures are raised as
the httpx exceptions the controller already tells apart: a ``ConnectError``
means that nothing was sent, a ``ReadError`` or ``ReadTimeout`` that the
outcome is unknown.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
from collections.abc import Callable
from typing import Any, cast

import httpx

Handler = Callable[[str, dict[str, Any]], None]
RequestHandler = Callable[[int | str, str, dict[str, Any]], None]

_CLIENT_INFO = {"name": "subcontractor", "title": "Subcontractor", "version": "1"}
# One message is one line, and a thread's whole history can be one message.
_MAX_LINE_BYTES = 256 * 1024 * 1024
_START_TIMEOUT_S = 60.0
_QUESTION_TIMEOUT_S = 15.0


class CodexError(Exception):
    """Codex refused a request."""

    def __init__(self, method: str, error: dict[str, Any]) -> None:
        """Keep Codex's message and code."""
        self.code = error.get("code")
        self.message = str(error.get("message") or "unknown error")
        super().__init__(f"{method}: {self.message}")


class CodexClient:
    """One app-server generation at a time, started when first needed."""

    def __init__(
        self,
        binary: str,
        on_notification: Handler,
        on_request: RequestHandler,
        on_exit: Callable[[], None],
    ) -> None:
        """Set where Codex is and who handles what it sends."""
        self.binary = binary
        self._on_notification = on_notification
        self._on_request = on_request
        self._on_exit = on_exit
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._last_id = 0
        self._start_lock = asyncio.Lock()
        self._closed = False

    @property
    def running(self) -> bool:
        """Whether an initialised process is there to talk to."""
        return (
            self._process is not None
            and self._process.returncode is None
            and self._reader is not None
            and not self._reader.done()
        )

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        limit_s: float = 60.0,
        *,
        vital: bool = False,
    ) -> dict[str, Any]:
        """Send one request and return its result, starting Codex if needed.

        When a ``vital`` one is not answered in time, Codex may hang. If it does
        not answer a simple question either, it is stopped, to be started anew;
        if it does, the runs it is busy with are left alone.
        """
        async with self._start_lock:
            if self._closed:
                message = "Codex backend is closed"
                raise httpx.ConnectError(message)
            if not self.running:
                await self._start()
        try:
            return await self._call(method, params, limit_s)
        except httpx.ReadTimeout:
            if vital and not await self._responds():
                await self._kill()
            raise

    async def _responds(self) -> bool:
        with contextlib.suppress(CodexError):
            try:
                await self._call(
                    "config/read", {"includeLayers": False}, _QUESTION_TIMEOUT_S
                )
            except httpx.HTTPError:
                return False
        return True

    async def _kill(self) -> None:
        """Stop a hanging process; the reader tells everyone who waits for it."""
        process, reader = self._process, self._reader
        if process is not None and reader is not None:
            self._signal(process, signal.SIGKILL)
            await asyncio.wait({reader}, timeout=5.0)

    async def _start(self) -> None:
        await self._stop()
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.binary,
                "app-server",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                # Agents must not read this service's settings.
                env={
                    name: value
                    for name, value in os.environ.items()
                    if not name.startswith("OPENCODE_SUBAGENTS_")
                },
                limit=_MAX_LINE_BYTES,
                start_new_session=True,
            )
        except OSError as exc:
            message = f"Codex could not be started: {exc}"
            raise httpx.ConnectError(message) from exc
        self._reader = asyncio.create_task(
            self._read(self._process), name="subagents-codex-reader"
        )
        try:
            await self._call(
                "initialize", {"clientInfo": _CLIENT_INFO}, _START_TIMEOUT_S
            )
            self._send({"method": "initialized"})
        except (httpx.HTTPError, CodexError) as exc:
            await self._stop()
            message = f"Codex did not start: {exc}"
            raise httpx.ConnectError(message) from exc
        except asyncio.CancelledError:
            # Half started, it would pass for a process that is ready.
            await self._stop()
            raise

    async def _call(
        self, method: str, params: dict[str, Any] | None, limit_s: float
    ) -> dict[str, Any]:
        self._last_id += 1
        request_id = self._last_id
        reply: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = reply
        try:
            self._send({"id": request_id, "method": method, "params": params})
            async with asyncio.timeout(limit_s):
                message = await reply
        except TimeoutError as exc:
            text = f"Codex did not answer {method} in time"
            raise httpx.ReadTimeout(text) from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in message:
            raise CodexError(method, cast("dict[str, Any]", message["error"]))
        result = message.get("result")
        return cast("dict[str, Any]", result) if isinstance(result, dict) else {}

    def answer(self, request_id: int | str, result: dict[str, Any]) -> None:
        """Answer a request that Codex sent."""
        self._send({"id": request_id, "result": result})

    def refuse(self, request_id: int | str, reason: str) -> None:
        """Tell Codex that a request of its own is not supported."""
        self._send({"id": request_id, "error": {"code": -32601, "message": reason}})

    def _send(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.returncode is not None or process.stdin is None:
            text = "Codex is not running"
            raise httpx.ConnectError(text)
        process.stdin.write(json.dumps(message).encode() + b"\n")

    async def _read(self, process: asyncio.subprocess.Process) -> None:
        """Pass on what Codex sends, until its output ends."""
        output = cast("asyncio.StreamReader", process.stdout)
        try:
            async for line in output:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._dispatch(cast("dict[str, Any]", message))
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("Codex's output could not be read")
        finally:
            for reply in self._pending.values():
                if not reply.done():
                    reply.set_exception(httpx.ReadError("Codex stopped"))
            self._signal(process, signal.SIGKILL)
            if not self._closed:
                self._on_exit()

    def _dispatch(self, message: dict[str, Any]) -> None:
        method, request_id = message.get("method"), message.get("id")
        raw = message.get("params")
        params = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
        try:
            if isinstance(method, str):
                if isinstance(request_id, (int, str)):
                    self._on_request(request_id, method, params)
                else:
                    self._on_notification(method, params)
            elif isinstance(request_id, int):
                reply = self._pending.get(request_id)
                if reply is not None and not reply.done():
                    reply.set_result(message)
        except Exception:
            # One message in an unexpected form must not end the connection.
            logging.getLogger(__name__).exception("Codex message %s failed", method)

    @staticmethod
    def _signal(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
        """Signal Codex and what it started."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sig)

    async def _stop(self) -> None:
        process, reader = self._process, self._reader
        self._process = self._reader = None
        if process is not None:
            if process.returncode is None:
                self._signal(process, signal.SIGTERM)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=2.0)
            self._signal(process, signal.SIGKILL)
            await process.wait()
        if reader is not None and reader is not asyncio.current_task():
            await asyncio.gather(reader, return_exceptions=True)

    async def rest(self) -> None:
        """Stop Codex until it is needed again."""
        async with self._start_lock:
            await self._stop()

    async def close(self) -> None:
        """Stop Codex for good."""
        self._closed = True
        async with self._start_lock:
            await self._stop()
