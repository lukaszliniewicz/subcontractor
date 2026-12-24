# pyright: reportPrivateUsage=false
"""Focused regressions for multiple MCP clients and lifecycle control."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState


class Reply:
    """Small deterministic OpenCode API response."""

    def __init__(self, data: object) -> None:
        """Capture a fake API envelope."""
        self.data = data

    def json(self) -> object:
        """Return the fake API envelope."""
        return self.data


def make_controller() -> tuple[OpenCodeController, RunState]:
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_hardening", "ses_hardening", Path("/tmp"), "plan")
    controller._runs[run.run_id] = run
    return controller, run


async def no_children(run: RunState) -> bool:
    """Return successful child discovery without external calls."""
    del run
    return True


async def empty_backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
    """Simulate an idle OpenCode API."""
    del method, kwargs
    return Reply({"data": {} if path == "/api/session/active" else []})


@pytest.mark.asyncio
async def test_false_interrupt_does_not_confirm_cancel() -> None:
    """A 200 OK response with interrupted=false must not be treated as success."""
    controller, run = make_controller()
    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=False)  # type: ignore[method-assign]
    controller._request = empty_backend  # type: ignore[method-assign]

    result = await controller.cancel(run.run_id)
    assert result["ok"] is False
    assert result["status"] == "cancel_unconfirmed"
    assert run.session_id not in result["interrupt_evidence"]


@pytest.mark.asyncio
async def test_cancel_completed_is_idempotent_and_preserves_output() -> None:
    """An accidental cancellation should not destroy an already-ready answer."""
    controller, run = make_controller()
    run.phase = "completed"
    run.result = "Answer already delivered"
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=True)  # type: ignore[method-assign]
    controller._request = empty_backend  # type: ignore[method-assign]

    first = await controller.cancel(run.run_id)
    second = await controller.cancel(run.run_id)

    assert first["ok"] is True
    assert second["ok"] is True
    assert first["status"] == second["status"] == "completed"
    assert controller.get(run.run_id)["output_text"] == "Answer already delivered"
    controller._interrupt_session.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_concurrent_polls_cannot_replay_older_assistant_text() -> None:
    """A late snapshot must never append a shorter obsolete streaming prefix."""
    controller, run = make_controller()

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: "busy"}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return Reply({"data": []})
        return Reply({"data": {"outcome": None}})

    controller._request = request  # type: ignore[method-assign]
    controller._refresh_children = no_children  # type: ignore[method-assign]
    first_fetch = asyncio.Event()
    release_first_fetch = asyncio.Event()
    fetch_count = 0

    async def messages(session_id: str) -> list[dict[str, Any]]:
        del session_id
        nonlocal fetch_count
        fetch_count += 1
        if fetch_count == 1:
            first_fetch.set()
            await release_first_fetch.wait()
            text = "HEL"
        else:
            text = "HELLO"
        return [
            {
                "id": "msg_one",
                "type": "assistant",
                "content": [{"type": "text", "text": text}],
            },
        ]

    controller._list_messages = messages  # type: ignore[method-assign]
    first = asyncio.create_task(controller._poll(run))
    await asyncio.wait_for(first_fetch.wait(), timeout=1)
    second = asyncio.create_task(controller._poll(run))
    # With single-flight the second poll waits for the first.
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(asyncio.shield(second), timeout=0.05)
    release_first_fetch.set()
    await asyncio.gather(first, second)

    # Both concurrent clients shared the first fetch rather than queueing a
    # second full request burst behind the first.
    assert fetch_count == 1
    assert run.result == "HEL"
    await controller._poll(run)
    assert fetch_count == 2
    assert run.result == "HELLO"


@pytest.mark.asyncio
async def test_late_missing_session_poll_does_not_overwrite_cancel() -> None:
    """A 404 received after confirmed cancellation cannot mutate terminal status."""
    controller, run = make_controller()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == f"/api/session/{run.session_id}":
            entered.set()
            await release.wait()
            req = httpx.Request("GET", f"http://localhost{path}")
            resp = httpx.Response(404, request=req)
            message = "not found"
            raise httpx.HTTPStatusError(message, request=req, response=resp)
        return Reply({"data": {} if path == "/api/session/active" else []})

    controller._request = request  # type: ignore[method-assign]
    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=True)  # type: ignore[method-assign]
    delayed_poll = asyncio.create_task(controller._poll(run))
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert (await controller.cancel(run.run_id))["status"] == "cancelled"
    release.set()
    await delayed_poll
    assert run.phase == "cancelled"


@pytest.mark.asyncio
async def test_new_message_cannot_race_a_requested_cancellation() -> None:
    """Once cancel has been requested, dispatching a new prompt is forbidden."""
    controller, run = make_controller()
    interrupt_entered = asyncio.Event()
    interrupt_release = asyncio.Event()
    prompts: list[str] = []

    async def interrupt(session_id: str) -> bool:
        del session_id
        interrupt_entered.set()
        await interrupt_release.wait()
        return True

    async def prompt(session_id: str, text: str, delivery: str) -> dict[str, Any]:
        del session_id, delivery
        prompts.append(text)
        return {}

    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._request = empty_backend  # type: ignore[method-assign]
    controller._interrupt_session = interrupt  # type: ignore[method-assign]
    controller._post_prompt = prompt  # type: ignore[method-assign]
    controller._poll = AsyncMock()  # type: ignore[method-assign]
    stop = asyncio.create_task(controller.cancel(run.run_id))
    await asyncio.wait_for(interrupt_entered.wait(), timeout=1)
    message_task = asyncio.create_task(
        controller.message(run.run_id, "do not dispatch", "queue")
    )
    await asyncio.sleep(0.02)
    assert prompts == []
    interrupt_release.set()
    await stop
    response = await message_task

    assert response["ok"] is False
    assert prompts == []


@pytest.mark.asyncio
async def test_malformed_active_sessions_must_not_claim_completion() -> None:
    """An API shape change must warn instead of silently treating the run as idle."""
    controller, run = make_controller()

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": []})
        if path.endswith(("/permission", "/form", "/inbox")):
            return Reply({"data": []})
        return Reply({"data": {"outcome": "succeeded"}})

    controller._request = request  # type: ignore[method-assign]
    controller._list_messages = AsyncMock(return_value=[])  # type: ignore[method-assign]
    controller._refresh_children = no_children  # type: ignore[method-assign]

    await controller._poll(run)
    assert run.phase == "running"
    assert run.warning is not None
    assert "active" in run.warning


@pytest.mark.asyncio
async def test_unconfirmed_cancel_occupies_capacity(tmp_path: Path) -> None:
    """A possibly-live cancelled run still consumes a concurrency slot."""
    controller = OpenCodeController("opencode", "provider/model", max_concurrent_runs=1)
    run = RunState(
        "run_unconfirmed",
        "ses_unconfirmed",
        tmp_path,
        "plan",
        phase="cancel_unconfirmed",
    )
    controller._runs[run.run_id] = run
    controller._ensure_server = AsyncMock()  # type: ignore[method-assign]
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=False)  # type: ignore[method-assign]

    async def still_busy(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: "busy"}})
        return Reply({"data": []})

    controller._request = still_busy  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="maximum concurrent"):
        await controller.start("test", tmp_path, "plan", 0)
    controller._ensure_server.assert_not_awaited()  # type: ignore[attr-defined]
    controller._interrupt_session.assert_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_cancel_drains_existing_prompt_before_interrupt() -> None:
    """A prompt already being dispatched must finish before cancellation runs."""
    controller, run = make_controller()
    prompt_entered = asyncio.Event()
    prompt_release = asyncio.Event()
    interrupt_called = asyncio.Event()
    sequence: list[str] = []

    async def prompt(session_id: str, text: str, delivery: str) -> dict[str, Any]:
        del session_id, text, delivery
        sequence.append("prompt.started")
        prompt_entered.set()
        await prompt_release.wait()
        sequence.append("prompt.finished")
        return {}

    async def interrupt(session_id: str) -> bool:
        del session_id
        sequence.append("interrupt")
        interrupt_called.set()
        return True

    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._request = empty_backend  # type: ignore[method-assign]
    controller._post_prompt = prompt  # type: ignore[method-assign]
    controller._interrupt_session = interrupt  # type: ignore[method-assign]
    controller._poll = AsyncMock()  # type: ignore[method-assign]

    message_task = asyncio.create_task(
        controller.message(run.run_id, "started before cancellation", "queue")
    )
    await asyncio.wait_for(prompt_entered.wait(), timeout=1)
    stop_task = asyncio.create_task(controller.cancel(run.run_id))
    await asyncio.sleep(0)
    assert interrupt_called.is_set() is False
    rejected = await controller.message(run.run_id, "too late", "queue")
    assert rejected["ok"] is False
    prompt_release.set()
    assert (await asyncio.wait_for(message_task, timeout=1))["ok"] is True
    assert (await asyncio.wait_for(stop_task, timeout=1))["status"] == "cancelled"
    assert sequence == ["prompt.started", "prompt.finished", "interrupt"]


@pytest.mark.asyncio
async def test_false_interrupt_with_active_session_remains_unconfirmed() -> None:
    """An idle signal alone must not cancel a session still reported as busy."""
    controller, run = make_controller()
    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=False)  # type: ignore[method-assign]

    async def active_backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {run.session_id: "busy"}})
        return Reply({"data": []})

    controller._request = active_backend  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["ok"] is False
    assert result["status"] == "cancel_unconfirmed"
    assert result["still_active"] == [run.session_id]
    assert controller._interrupt_session.await_count == 3  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_cancel_waits_for_initial_prompt_dispatch(tmp_path: Path) -> None:
    """Run discovery in another client must not bypass cancellation fencing."""
    controller = OpenCodeController("opencode", "provider/model")
    entered = asyncio.Event()
    release = asyncio.Event()
    interrupted = asyncio.Event()
    events: list[str] = []

    async def request(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session":
            return Reply({"data": {"id": "ses_new"}})
        return Reply({"data": {} if path == "/api/session/active" else []})

    async def initial_prompt(session: str, text: str, delivery: str) -> dict[str, Any]:
        del session, text, delivery
        events.append("prompt.entered")
        entered.set()
        await release.wait()
        events.append("prompt.ack")
        return {}

    async def interrupt(session: str) -> bool:
        del session
        events.append("interrupt")
        interrupted.set()
        return True

    controller._ensure_server = AsyncMock()  # type: ignore[method-assign]
    controller._request = request  # type: ignore[method-assign]
    controller._post_prompt = initial_prompt  # type: ignore[method-assign]
    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._interrupt_session = interrupt  # type: ignore[method-assign]
    controller._poll = AsyncMock()  # type: ignore[method-assign]

    launch = asyncio.create_task(controller.start("new task", tmp_path, "plan", 0))
    await asyncio.wait_for(entered.wait(), timeout=1)
    [run_id] = [item["run_id"] for item in controller.list_runs()]
    cancelling = asyncio.create_task(controller.cancel(run_id))
    await asyncio.sleep(0)
    assert interrupted.is_set() is False
    release.set()
    await asyncio.wait_for(launch, timeout=1)
    cancelled = await asyncio.wait_for(cancelling, timeout=1)
    assert cancelled["status"] == "cancelled"
    assert events == ["prompt.entered", "prompt.ack", "interrupt"]


@pytest.mark.asyncio
async def test_interrupt_http_failure_cannot_be_mistaken_for_idle() -> None:
    """Transport failure plus an empty active list is not an idle acknowledgement."""
    controller, run = make_controller()
    controller._refresh_children = no_children  # type: ignore[method-assign]

    async def interrupt(session_id: str) -> bool:
        del session_id
        request = httpx.Request("POST", "http://localhost/interrupt")
        message = "transport failed"
        raise httpx.ConnectError(message, request=request)

    controller._interrupt_session = interrupt  # type: ignore[method-assign]
    controller._request = empty_backend  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["ok"] is False
    assert result["status"] == "cancel_unconfirmed"
    assert run.session_id in result["errors"]
    assert run.session_id not in result["interrupt_evidence"]


@pytest.mark.asyncio
async def test_child_page_limit_fails_closed() -> None:
    """Truncated child discovery must not falsely claim full cancellation coverage."""
    controller, run = make_controller()

    async def page(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method
        if (
            path == "/api/session"
            and kwargs.get("params", {}).get("parentID") == run.session_id
        ):
            return Reply({"data": [{"id": f"child_{i}"} for i in range(51)]})
        return Reply({"data": []})

    controller._request = page  # type: ignore[method-assign]
    fully_discovered = await controller._refresh_children(run)
    assert fully_discovered is False
    assert len(run.child_sessions) == 51


@pytest.mark.asyncio
async def test_old_inbox_failure_does_not_poison_retry() -> None:
    """A transient inbox error does not survive a later confirmed idle check."""
    controller, run = make_controller()
    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=False)  # type: ignore[method-assign]
    inbox_calls = 0

    async def flaky_backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        nonlocal inbox_calls
        if path == "/api/session/active":
            return Reply({"data": {}})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": "interrupted"}})
        if path.endswith("/inbox"):
            inbox_calls += 1
            request = httpx.Request("GET", f"http://localhost{path}")
            code = 500 if inbox_calls == 1 else 404
            response = httpx.Response(code, request=request)
            message = "transient error"
            raise httpx.HTTPStatusError(message, request=request, response=response)
        return Reply({"data": []})

    controller._request = flaky_backend  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["status"] == "cancelled"
    assert result["errors"] == {}
    assert inbox_calls >= 2


@pytest.mark.asyncio
async def test_cancel_preserves_output_when_backend_finished_unpolled() -> None:
    """A completed backend result survives cancellation before the next waiter."""
    controller, run = make_controller()
    run.result = "Finished answer, not yet polled"

    async def completed_backend(method: str, path: str, **kwargs: Any) -> Reply:  # noqa: ANN401
        del method, kwargs
        if path == "/api/session/active":
            return Reply({"data": {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return Reply({"data": []})
        if path == f"/api/session/{run.session_id}":
            return Reply({"data": {"outcome": "succeeded"}})
        return Reply({"data": []})

    controller._request = completed_backend  # type: ignore[method-assign]
    controller._refresh_children = no_children  # type: ignore[method-assign]
    controller._list_messages = AsyncMock(return_value=[])  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=True)  # type: ignore[method-assign]

    result = await controller.cancel(run.run_id)
    assert result["status"] == "cancelled"
    assert run.phase == "cancelled"
    assert run.cancel_requested is True
    assert (
        controller.get(run.run_id)["output_text"] == "Finished answer, not yet polled"
    )
    controller._interrupt_session.assert_awaited_once()  # type: ignore[attr-defined]
