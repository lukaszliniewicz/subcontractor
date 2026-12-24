# pyright: reportPrivateUsage=false
"""The shell waiter keeps activity reads out of the calling conversation."""

from __future__ import annotations

import json
from typing import cast
from unittest.mock import AsyncMock, Mock, call

import pytest
from mcp import Client
from mcp.types import CallToolResult, TextContent

from subcontractor import service_client, wait_for_run


def _result(status: str, cursor: int) -> CallToolResult:
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(
                    {"status": status, "cursor": cursor, "run_id": "run_a"}
                ),
            )
        ]
    )


@pytest.mark.asyncio
async def test_waiter_advances_cursor_and_stops_for_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wait_for_run, "MIN_REQUEST_INTERVAL_S", 0)
    invoke = AsyncMock(side_effect=[_result("running", 7), _result("needs_input", 8)])
    client = cast("Client", Mock(spec=Client, call_tool=invoke))

    code, result = await wait_for_run._wait(
        client, "run_a", wait_s=42, stall_s=5400, attention_mode=True
    )

    assert code == 2
    assert result["status"] == "needs_input"
    assert invoke.await_args_list == [
        call(
            "wait_agent",
            {
                "run_id": "run_a",
                "cursor": cursor,
                "wait_s": 42,
                "until": "attention",
            },
            read_timeout_seconds=50,
        )
        for cursor in (0, 7)
    ]


@pytest.mark.asyncio
async def test_waiter_reports_stall_without_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter((0, 0, 6))
    monkeypatch.setattr(wait_for_run, "monotonic", lambda: next(ticks))
    invoke = AsyncMock(return_value=_result("running", 0))
    client = cast("Client", Mock(spec=Client, call_tool=invoke))

    code, result = await wait_for_run._wait(client, "run_a", wait_s=5, stall_s=5)

    assert code == 3
    assert result["status"] == "stalled"
    assert result["last_run_status"] == "running"
    invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_waiter_reports_service_shutdown_without_retrying() -> None:
    response = CallToolResult(
        content=[
            TextContent(
                type="text", text='{"status":"running","wait_reason":"service_closing"}'
            )
        ]
    )
    invoke = AsyncMock(return_value=response)
    client = cast("Client", Mock(spec=Client, call_tool=invoke))

    code, result = await wait_for_run._wait(
        client, "run_a", wait_s=42, stall_s=5400, attention_mode=True
    )
    assert code == 4
    assert result["wait_reason"] == "service_closing"
    invoke.assert_awaited_once()


def test_waiter_rejects_a_non_snapshot_payload() -> None:
    response = CallToolResult(content=[TextContent(type="text", text="[]")])
    with pytest.raises(TypeError, match="did not return a JSON object"):
        service_client.tool_payload(response)


@pytest.mark.asyncio
async def test_waiter_marks_a_flagged_completion() -> None:
    """A completed run with flags exits 5, so the caller looks at it."""
    flagged = CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "status": "completed",
                        "cursor": 3,
                        "run_id": "run_a",
                        "flags": [{"code": "empty_reply", "detail": "x"}],
                    }
                ),
            )
        ]
    )
    client = cast(
        "Client", Mock(spec=Client, call_tool=AsyncMock(return_value=flagged))
    )
    code, result = await wait_for_run._wait(client, "run_a", wait_s=5, stall_s=60)
    assert code == wait_for_run.FLAGGED_EXIT_CODE == 5
    assert result["flags"][0]["code"] == "empty_reply"
