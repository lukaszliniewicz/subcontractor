# pyright: reportPrivateUsage=false, reportUnknownMemberType=false
"""Regression cases identified by the delegated code audit."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path


class FakeResponse:
    """Small test-only HTTP response envelope."""

    def __init__(self, data: object) -> None:
        """Hold the decoded response."""
        self.data = data

    def json(self) -> object:
        """Return the stored JSON value."""
        return self.data


def make_run(tmp_path: Path, name: str = "audit") -> RunState:
    """Return a minimal run with no real OpenCode process."""
    return RunState(f"run_{name}", f"session_{name}", tmp_path, "plan")


def default_response(url: str, *, outcome: str = "succeeded") -> FakeResponse:
    """Produce a healthy completed-session API response."""
    if url == "/api/session/active":
        return FakeResponse({"data": {}})
    if url == "/api/experimental/job" or url.endswith(
        ("/permission", "/form", "/inbox")
    ):
        return FakeResponse({"data": []})
    if url.endswith("/message"):
        return FakeResponse(
            {
                "data": [
                    {"id": "idle_1", "type": "idle", "outcome": outcome},
                    {
                        "id": "assistant_1",
                        "type": "assistant",
                        "content": [{"type": "text", "text": "ANSWER"}],
                    },
                ],
                "cursor": {"next": None},
            }
        )
    return FakeResponse({"data": {"outcome": outcome}})


@pytest.mark.asyncio
async def test_message_failure_reports_warning_and_recovers(
    tmp_path: Path,
) -> None:
    """A finished turn whose messages cannot be read waits for its final text."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    broken = True

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if broken and url.endswith("/message"):
            message = "temporary unavailable"
            raise httpx.ConnectError(
                message,
                request=httpx.Request("GET", "http://localhost/message"),
            )
        return default_response(url)

    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.phase == "running"
    assert "message retrieval unavailable" in (run.warning or "")
    assert run.result == ""

    broken = False
    await controller._poll(run)
    assert run.phase == "completed"
    assert run.warning is None
    assert run.result == "ANSWER"


@pytest.mark.asyncio
async def test_unreadable_messages_complete_the_run_after_a_few_polls(
    tmp_path: Path,
) -> None:
    """A session that stays unreadable does not keep its run running for ever."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url.endswith("/message"):
            message = "temporary unavailable"
            raise httpx.ConnectError(
                message,
                request=httpx.Request("GET", "http://localhost/message"),
            )
        return default_response(url)

    controller._request = request  # type: ignore[method-assign]
    phases: list[str] = []
    for _ in range(4):
        await controller._poll(run)
        phases.append(run.phase)
    assert phases == ["running", "running", "running", "completed"]
    assert "message retrieval unavailable" in (run.warning or "")


@pytest.mark.asyncio
async def test_secondary_http_404_not_treated_as_missing_session(
    tmp_path: Path,
) -> None:
    """A missing inbox endpoint cannot prove the root session is missing."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url.endswith("/inbox"):
            message = "inbox temporarily absent"
            response = httpx.Response(
                404,
                request=httpx.Request("GET", "http://localhost" + url),
            )
            raise httpx.HTTPStatusError(
                message, request=response.request, response=response
            )
        if url == "/api/session/active":
            return FakeResponse({"data": {run.session_id: "busy"}})
        return default_response(url)

    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.phase == "running"
    assert run.error is None
    assert "inbox" in (run.warning or "")

    async def healthy_request(
        _method: str, url: str, **_kwargs: object
    ) -> FakeResponse:
        return default_response(url)

    controller._request = healthy_request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.phase == "completed"
    assert run.error is None
    assert run.warning is None


@pytest.mark.asyncio
async def test_stale_failed_outcome_does_not_override_active_turn(
    tmp_path: Path,
) -> None:
    """A prior failed turn does not defeat the current active session."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url == "/api/session/active":
            return FakeResponse({"data": {run.session_id: "busy"}})
        return default_response(url, outcome="failed")

    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.phase == "running"
    assert run.error is None


@pytest.mark.asyncio
async def test_failed_message_fetch_never_erases_seen_ids(tmp_path: Path) -> None:
    """A transient empty fetch must not trigger duplicate output collection."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    run.result = "ANSWER"
    run.seen_message_ids = {str(i) for i in range(5001)}
    run.seen_message_ids.add("assistant_1")
    run.seen_message_ids.add("idle_1")
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    broken = True

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if broken and url.endswith("/message"):
            message = "temporary unavailable"
            raise httpx.ConnectError(
                message,
                request=httpx.Request("GET", "http://localhost/message"),
            )
        return default_response(url)

    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert "assistant_1" in run.seen_message_ids
    broken = False
    await controller._poll(run)
    assert run.result == "ANSWER"


def test_sqlite_store_never_changes_shared_directory_permissions(
    tmp_path: Path,
) -> None:
    """A shared directory must not be chmodded to 0700."""
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    with pytest.raises(PermissionError, match="directory must be private"):
        RunStore(shared / "runs.sqlite3")
    assert shared.stat().st_mode & 0o777 == 0o755


def test_restore_skips_bad_run_rows_without_losing_valid_rows(
    tmp_path: Path,
) -> None:
    """One invalid JSON or older schema row cannot prevent MCP startup."""
    state_file = tmp_path / "private" / "runs.sqlite3"
    store = RunStore(state_file)
    store.save(
        {
            "run_id": "run_valid",
            "session_id": "session_valid",
            "directory": str(tmp_path),
            "agent": "plan",
        }
    )
    with sqlite3.connect(state_file) as db:
        db.execute(
            "INSERT INTO runs(run_id, payload) VALUES (?, ?)",
            ("run_old", '{"run_id":"run_old"}'),
        )
        db.execute(
            "INSERT INTO runs(run_id, payload) VALUES (?, ?)",
            ("run_json", "{invalid"),
        )

    restored = OpenCodeController("opencode", "provider/model", state_path=state_file)
    assert [item["run_id"] for item in restored.list_runs()] == ["run_valid"]


def test_snapshots_have_independent_cursors_and_bounded_tail(tmp_path: Path) -> None:
    """Polling cannot consume another caller's events or lose the final answer."""
    controller = OpenCodeController("opencode", "provider/model", max_output_chars=45)
    run = make_run(tmp_path)
    run.phase = "completed"
    run.result = "A" * 80 + "TAIL"
    for i in range(3):
        controller._record(run, "event", {"index": i})
    first = controller._snapshot(run, 0)
    second = controller._snapshot(run, 0)
    assert first["activity"] == second["activity"]
    assert first["cursor"] == second["cursor"] == 3
    assert first["truncated"] is True
    assert first["output_text"].endswith("TAIL")
    assert len(first["output_text"]) <= 45
    assert first["output_text_offset"] > run.output_base


@pytest.mark.asyncio
async def test_two_messages_keep_run_busy_until_both_complete(tmp_path: Path) -> None:
    """An early finishing control must not clear another in-flight operation."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._poll = AsyncMock()  # type: ignore[method-assign]
    entered = asyncio.Event()
    released = asyncio.Event()

    async def prompt(session_id: str, text: str, delivery: str) -> dict[str, Any]:
        del session_id, delivery
        if text == "slow":
            entered.set()
            await released.wait()
        return {}

    controller._post_prompt = prompt  # type: ignore[method-assign]
    first = asyncio.create_task(controller.message(run.run_id, "slow", "queue"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    second = await controller.message(run.run_id, "fast", "queue")
    assert second["ok"] is True
    assert run.busy is True
    assert run.inflight_controls == 1
    released.set()
    await first
    assert run.busy is False
    assert run.inflight_controls == 0


@pytest.mark.asyncio
async def test_cancel_404_for_consumed_inbox_item_is_ok(tmp_path: Path) -> None:
    """A missing inbox item means it no longer needs cancellation."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del kwargs
        if method == "DELETE":
            message = "item already gone"
            response = httpx.Response(
                404,
                request=httpx.Request("DELETE", "http://localhost" + url),
            )
            raise httpx.HTTPStatusError(
                message, request=response.request, response=response
            )
        if url == "/api/session/active":
            return FakeResponse({"data": {}})
        if url.endswith("/inbox"):
            return FakeResponse({"data": [{"id": "queued_1"}]})
        return FakeResponse({"data": []})

    controller._request = request  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["ok"] is True
    assert result["status"] == "cancelled"
    assert run.phase == "cancelled"


@pytest.mark.asyncio
async def test_cancel_detects_new_child_during_interrupt(tmp_path: Path) -> None:
    """A descendant discovered after the first interrupt must be cancelled."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    refresh_count = 0

    async def refresh(state: RunState) -> bool:
        nonlocal refresh_count
        refresh_count += 1
        if refresh_count == 2:
            state.child_sessions.add("child_late")
        return True

    controller._refresh_children = refresh  # type: ignore[method-assign]
    interrupt = AsyncMock(return_value=True)
    controller._interrupt_session = interrupt  # type: ignore[method-assign]

    async def request(_method: str, path: str, **_kwargs: object) -> FakeResponse:
        return default_response(path)

    controller._request = request  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["ok"] is True
    assert run.phase == "cancelled"
    assert any(call.args == ("child_late",) for call in interrupt.await_args_list)


@pytest.mark.asyncio
async def test_cancel_incomplete_discovery_is_not_success(tmp_path: Path) -> None:
    """Partial child discovery must result in an explicit unconfirmed cancel."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=False)  # type: ignore[method-assign]
    controller._interrupt_session = AsyncMock(return_value=True)  # type: ignore[method-assign]
    controller._request = AsyncMock(return_value=FakeResponse({"data": {}}))  # type: ignore[method-assign]
    result = await controller.cancel(run.run_id)
    assert result["status"] == "cancel_unconfirmed"
    assert run.phase == "cancel_unconfirmed"
    assert result["errors"]["discovery"]


@pytest.mark.asyncio
async def test_interrupt_response_uses_data_envelope() -> None:
    """Do not report interruption success when v2 says it was idle."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._request = AsyncMock(
        return_value=FakeResponse({"data": {"interrupted": False}})
    )  # type: ignore[method-assign]
    assert await controller._interrupt_session("session_a") is False
    controller._request = AsyncMock(
        return_value=FakeResponse({"data": {"interrupted": True}})
    )  # type: ignore[method-assign]
    assert await controller._interrupt_session("session_a") is True


@pytest.mark.asyncio
async def test_streamed_assistant_updates_are_not_lost_or_duplicated(
    tmp_path: Path,
) -> None:
    """OpenCode can update the same assistant message as its text streams in."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path, "stream")
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    stage = 0

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url == "/api/session/active":
            return FakeResponse(
                {"data": {run.session_id: "busy"} if stage == 0 else {}}
            )
        if url == "/api/experimental/job" or url.endswith(
            ("/permission", "/form", "/inbox")
        ):
            return FakeResponse({"data": []})
        if url.endswith("/message"):
            text = "HEL" if stage == 0 else "HELLO"
            status = "streaming" if stage == 0 else "completed"
            assistant = {
                "id": "assistant-stream",
                "type": "assistant",
                "content": [
                    {
                        "type": "tool",
                        "name": "read",
                        "id": "call1",
                        "state": {"status": status},
                    },
                    {"type": "text", "text": text},
                ],
            }
            messages = [assistant]
            if stage > 0:
                messages = [{"id": "idle-stream", "type": "idle"}, assistant]
            return FakeResponse({"data": messages, "cursor": {"next": None}})
        return FakeResponse({"data": {"outcome": "succeeded" if stage > 0 else None}})

    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.result == "HEL"
    assert run.phase == "running"
    stage = 1
    await controller._poll(run)
    assert run.result == "HELLO"
    assert run.phase == "completed"
    await controller._poll(run)
    assert run.result == "HELLO"
    tools = [e for e in run.activity if e["type"] == "tool"]
    assert [e["data"]["status"] for e in tools] == ["streaming", "completed"]


@pytest.mark.asyncio
async def test_permission_request_survives_restart_and_blocks_new_prompt(
    tmp_path: Path,
) -> None:
    """A restored run must not silently hide a permission prompt."""
    state_path = tmp_path / "store" / "runs.sqlite3"
    original = OpenCodeController("opencode", "provider/model", state_path=state_path)
    run = make_run(tmp_path, "perm")
    run.phase = "needs_permission"
    run.pending_permissions = {
        "permission1": {
            "id": "permission1",
            "sessionID": run.session_id,
            "action": "read",
            "private_extra": "not persisted",
        }
    }
    original._persist(run)

    restored = OpenCodeController("opencode", "provider/model", state_path=state_path)
    recovered = restored.get(run.run_id)
    assert recovered["status"] == "needs_permission"
    assert recovered["permissions"][0]["id"] == "permission1"
    assert "private_extra" not in recovered["permissions"][0]
    restored._poll = AsyncMock()  # type: ignore[method-assign]
    outcome = await restored.message(run.run_id, "another task", "queue")
    assert outcome["ok"] is False
    assert "pending permissions" in outcome["error"]


def _streaming_request(
    texts: list[list[str]], *, outcome: str | None
) -> tuple[Any, list[int]]:
    """Serve one assistant message whose text parts grow on each message read."""
    reads = [0]

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url.endswith("/message"):
            parts = texts[min(reads[0], len(texts) - 1)]
            reads[0] += 1
            data: list[dict[str, Any]] = [
                {
                    "id": "assistant_1",
                    "type": "assistant",
                    "content": [{"type": "text", "text": part} for part in parts],
                }
            ]
            if outcome is not None:
                data.insert(0, {"id": "idle_1", "type": "idle", "outcome": outcome})
            return FakeResponse({"data": data, "cursor": {"next": None}})
        if outcome is None and not url.endswith(
            ("/permission", "/form", "/inbox", "/job", "/active")
        ):
            return FakeResponse({"data": {}})
        return default_response(url)

    return request, reads


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("Hello ", "Hello world", "Hello world"),
        (
            "First paragraph.\n\n",
            "First paragraph.\n\nSecond.",
            "First paragraph.\n\nSecond.",
        ),
        ("Line\n", "Line\nnext", "Line\nnext"),
    ],
)
@pytest.mark.asyncio
async def test_whitespace_at_a_poll_boundary_is_kept(
    tmp_path: Path, first: str, second: str, expected: str
) -> None:
    """Text that ends in whitespace on one poll continues correctly on the next."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    request, _ = _streaming_request([[first], [second]], outcome=None)
    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    await controller._poll(run)
    assert run.result == expected


@pytest.mark.asyncio
async def test_new_messages_start_new_paragraphs_append_only(tmp_path: Path) -> None:
    """A second message is separated by one blank line and never rewrites the first."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    run.result = "Earlier answer\n"
    run.last_output_message_id = "older"
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    request, _ = _streaming_request([["  New message"]], outcome=None)
    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.result == "Earlier answer\n\nNew message"


@pytest.mark.asyncio
async def test_completed_run_is_polled_again_for_late_text(tmp_path: Path) -> None:
    """The monitor re-reads a newly completed run, so late text is kept."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    request, reads = _streaming_request(
        [["Report, first half"], ["Report, first half and the rest."]],
        outcome="succeeded",
    )
    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.phase == "completed"
    assert controller._monitored(run)
    await controller._poll(run)
    assert run.result == "Report, first half and the rest."
    await controller._poll(run)
    assert reads[0] == 3
    assert not controller._monitored(run)


@pytest.mark.asyncio
async def test_activity_wait_does_not_hammer_a_quiet_run(tmp_path: Path) -> None:
    """A quiet run is re-read about every 2.5 s, not twice a second."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    request, reads = _streaming_request([["Working on it"]], outcome=None)
    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    reads[0] = 0
    snapshot = await controller.wait(run.run_id, wait_seconds=3.0, until="activity")
    assert snapshot["status"] == "running"
    # The opening refresh plus at most one more within three seconds.
    assert reads[0] <= 2


@pytest.mark.asyncio
async def test_activity_wait_does_not_spin_when_refreshes_are_skipped(
    tmp_path: Path,
) -> None:
    """A run whose refreshes are skipped is still waited on calmly."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    controller._runs[run.run_id] = run
    calls = 0

    async def skipped(target: RunState, budget: float) -> bool:
        nonlocal calls
        del target, budget
        calls += 1
        return True

    controller._bounded_poll = skipped  # type: ignore[method-assign]
    await controller.wait(run.run_id, wait_seconds=1.0, until="activity")
    assert calls <= 2


@pytest.mark.asyncio
async def test_settle_polls_end_even_when_the_session_is_gone(tmp_path: Path) -> None:
    """A completed run whose session vanished is not polled for ever."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    run.phase = "completed"
    run.settle_polls = 2
    controller._runs[run.run_id] = run

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        response = httpx.Response(404, request=httpx.Request("GET", "http://x" + url))
        message = "gone"
        raise httpx.HTTPStatusError(
            message, request=response.request, response=response
        )

    controller._request = request  # type: ignore[method-assign]
    for _ in range(2):
        assert controller._monitored(run)
        await controller._poll(run)
    assert not controller._monitored(run)
    assert run.phase == "completed"


@pytest.mark.asyncio
async def test_whitespace_only_text_adds_no_empty_paragraph(tmp_path: Path) -> None:
    """A message that is so far only a newline is not separated yet."""
    controller = OpenCodeController("opencode", "provider/model")
    run = make_run(tmp_path)
    run.result = "Earlier answer"
    run.last_output_message_id = "older"
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    request, _ = _streaming_request([["\n"], ["\nNow the text"]], outcome=None)
    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.result == "Earlier answer"
    await controller._poll(run)
    assert run.result == "Earlier answer\n\nNow the text"
