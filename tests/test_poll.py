# pyright: reportPrivateUsage=false, reportUnknownMemberType=false

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState


class _FakeResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def json(self) -> object:
        return self._payload


def _base_poll_calls() -> list[Any]:
    """Side effects for one _poll: active, perms, forms, inbox, session."""
    return [
        _FakeResponse({"data": {}}),
        _FakeResponse({"data": []}),
        _FakeResponse({"data": []}),
        _FakeResponse({"data": []}),
        _FakeResponse({"data": {"id": "ses_poll"}}),
    ]


def _tail_calls() -> list[Any]:
    """Side effect for the _refresh_children call at the end of _poll."""
    return [_FakeResponse({"data": []})]


def _cursor_400() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://127.0.0.1:9999/api/session/ses_x/message")
    response = httpx.Response(400, request=request)
    return httpx.HTTPStatusError("bad cursor", request=request, response=response)


@pytest.mark.asyncio
async def test_poll_stays_running_without_trailing_idle() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        run_id="run_poll",
        session_id="ses_poll",
        directory=Path("/tmp"),
        agent="plan",
    )
    user_only = [{"id": "m1", "type": "user", "text": "hi"}]
    controller._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            *_base_poll_calls(),
            _FakeResponse({"data": user_only, "cursor": {"next": None}}),
            *_tail_calls(),
        ]
    )

    await controller._poll(run)

    assert run.phase == "running"
    assert run.result == ""


@pytest.mark.asyncio
async def test_poll_completes_on_trailing_idle() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        run_id="run_poll",
        session_id="ses_poll",
        directory=Path("/tmp"),
        agent="plan",
    )
    done = [
        {"id": "m1", "type": "user", "text": "hi"},
        {
            "id": "m2",
            "type": "assistant",
            "content": [{"type": "text", "text": "done here"}],
        },
        {"id": "m3", "type": "idle", "outcome": "succeeded"},
    ]
    controller._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            *_base_poll_calls(),
            _FakeResponse({"data": list(reversed(done)), "cursor": {"next": None}}),
            *_tail_calls(),
            _FakeResponse({"data": []}),
            _FakeResponse({"data": {}}),
        ]
    )

    await controller._poll(run)

    assert run.phase == "completed"
    assert run.result == "done here"


@pytest.mark.asyncio
async def test_list_messages_keeps_first_page_on_tail_400() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    first = [{"id": "m1", "type": "user", "text": "hi"}]
    controller._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            _FakeResponse({"data": first, "cursor": {"next": "opaque-tail"}}),
            _cursor_400(),
        ]
    )

    messages = await controller._list_messages("ses_poll")

    assert messages == first
    # Follow-up requests carry the opaque cursor and an explicit page size.
    _, kwargs = controller._request.call_args_list[1]
    assert kwargs["params"] == {"cursor": "opaque-tail", "limit": "200"}


@pytest.mark.asyncio
async def test_message_cursor_pages_keep_full_thousand_message_window() -> None:
    """OpenCode's cursor pages also receive limit=200, preserving full history."""
    controller = OpenCodeController("opencode", "provider/model")
    chronological = [{"id": f"msg_{n}", "type": "user"} for n in range(500)]
    descending = list(reversed(chronological))
    requested: list[dict[str, str]] = []

    async def pages(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> _FakeResponse:
        del method, path
        params = kwargs["params"]
        requested.append(params)
        assert params["limit"] == "200"
        if "cursor" not in params:
            return _FakeResponse(
                {
                    "data": descending[:200],
                    "cursor": {"next": "page_2"},
                }
            )
        if params["cursor"] == "page_2":
            return _FakeResponse(
                {
                    "data": descending[200:400],
                    "cursor": {"next": "page_3"},
                }
            )
        assert params["cursor"] == "page_3"
        return _FakeResponse(
            {
                "data": descending[400:],
                "cursor": {"next": None},
            }
        )

    controller._request = pages  # type: ignore[method-assign]
    messages = await controller._list_messages("ses_messages")
    assert [item["id"] for item in messages] == [item["id"] for item in chronological]
    assert requested == [
        {"order": "desc", "limit": "200"},
        {"cursor": "page_2", "limit": "200"},
        {"cursor": "page_3", "limit": "200"},
    ]
