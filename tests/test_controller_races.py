# pyright: reportPrivateUsage=false, reportUnknownMemberType=false

import asyncio
import signal
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import OpenCodeController, RunState


def make_run() -> RunState:
    return RunState(
        run_id="run_race",
        session_id="ses_race",
        directory=Path("/tmp"),
        agent="plan",
    )


def test_notify_uses_monotonic_generation() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run()

    controller._notify(run)
    first = run.change_generation
    controller._notify(run)

    assert first == 1
    assert run.change_generation == 2
    assert run.changed.is_set()


@pytest.mark.asyncio
async def test_cancel_owns_terminal_state() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run()
    controller._runs[run.run_id] = run
    controller._session_to_run[run.session_id] = run.run_id
    controller._interrupt_session = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def fake_request(method: str, path: str, **kwargs: object) -> _FakeResponse:
        del method, kwargs
        return _FakeResponse({"data": {} if path == "/api/session/active" else []})

    controller._request = fake_request  # type: ignore[method-assign]

    async def concurrent_poller() -> None:
        await asyncio.sleep(0)
        # A stale poll must not resurrect a cancelled run.
        await controller._poll(run)

    poll_task = asyncio.create_task(concurrent_poller())
    result = await controller.cancel(run.run_id)
    await poll_task

    assert result["status"] == "cancelled"
    assert run.phase == "cancelled"


class _FakeResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def json(self) -> object:
        return self._payload


@pytest.mark.asyncio
async def test_stop_server_clears_generation_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = OpenCodeController("opencode", "provider/model")
    signals: list[signal.Signals] = []

    def record(target: object, sig: signal.Signals) -> None:
        signals.append(sig)
        if sig == signal.SIGTERM:
            cast("Any", target).terminate()

    monkeypatch.setattr(controller_module, "_signal_group", record)

    class FakeClient:
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    class FakeProcess:
        returncode: int | None = None
        terminated = False

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        def kill(self) -> None:
            self.returncode = -9

    client = FakeClient()
    process = FakeProcess()

    async def drain() -> None:
        await asyncio.sleep(60)

    drain_task = asyncio.create_task(drain())
    controller._client = client  # type: ignore[assignment]
    controller._process = process  # type: ignore[assignment]
    controller._drain_task = drain_task
    controller._base_url = "http://127.0.0.1:9999"
    controller._password = "secret"  # noqa: S105 # type: ignore[assignment]

    await controller._stop_server()

    assert drain_task.cancelled()
    assert client.closed
    assert process.terminated
    # The whole process group is stopped, not only the backend.
    assert signals == [signal.SIGTERM, signal.SIGKILL]

    # A backend that died on its own may have left its children behind.
    signals.clear()
    crashed = FakeProcess()
    crashed.returncode = 1
    controller._process = crashed  # type: ignore[assignment]
    await controller._stop_server()
    assert signals == [signal.SIGKILL]
    assert controller._client is None
    assert controller._process is None
    assert controller._drain_task is None
    assert controller._base_url is None
    assert controller._password is None
