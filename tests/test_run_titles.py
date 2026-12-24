# pyright: reportPrivateUsage=false
"""Runs carry a title and their task, and say where the final reply starts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from subcontractor.run_titles import MAX_TITLE_CHARS, run_title

if TYPE_CHECKING:
    from pathlib import Path

MODEL = "provider/model"


@pytest.mark.parametrize(
    ("title", "task", "expected"),
    [
        ("Check the maths", "Read prices.py", "Check the maths"),
        ("  two \n lines", "x", "two"),
        (None, "\n\n## Review the parser\n\nLook at...", "Review the parser"),
        ("  ", "- first\n- second", "first"),
        (None, "---\n***\nReal text", "Real text"),
        (None, "", ""),
    ],
)
def test_titles_come_from_the_caller_or_the_task(
    title: str | None, task: str, expected: str
) -> None:
    """Markdown marks and blank lines say nothing."""
    assert run_title(title, task) == expected


def test_long_titles_end_at_a_word() -> None:
    """A list has room for one line."""
    named = run_title(None, "Compare the two parsers, " * 10)
    assert len(named) <= MAX_TITLE_CHARS
    assert named.endswith("…")
    assert not named.removesuffix("…").endswith((",", " "))
    assert len(run_title(None, "/very/long" * 30)) == MAX_TITLE_CHARS


def _reply(payload: object) -> httpx.Response:
    return httpx.Response(200, json=payload, request=httpx.Request("GET", "http://x"))


@pytest.mark.asyncio
async def test_a_run_keeps_its_title_and_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are shown in lists and on the dashboard, also after a restart."""
    path = tmp_path / "state" / "runs.db"
    controller = OpenCodeController("opencode", MODEL, state_path=path)
    bodies: list[dict[str, Any]] = []

    async def request(method: str, target: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        if (method, target) == ("POST", "/api/session"):
            bodies.append(kwargs["body"])
            return _reply({"data": {"id": "ses_1"}})
        return _reply({"data": []})

    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", request)
    task = "Read prices.py.\n\nThen say whether discount() is right."
    started = await controller.start(task, tmp_path, "plan", 0, title="Check maths")
    run_id = started["run_id"]
    assert started["title"] == "Check maths"
    assert bodies[0]["title"] == "Check maths"
    assert controller.list_runs()[0]["title"] == "Check maths"
    assert controller.observe()["runs"][0]["title"] == "Check maths"
    assert task not in str(controller.observe())
    await controller.close()

    monkeypatch.setattr("subcontractor.state_store._OWNED_LOCKS", {})
    later = OpenCodeController("opencode", MODEL, state_path=path)
    detail = later.inspect_run(run_id)
    assert (detail["run"]["title"], detail["task"]) == ("Check maths", task)


@pytest.mark.asyncio
async def test_the_final_reply_can_be_told_from_what_came_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard shows the result first, not the thinking aloud."""
    controller = OpenCodeController("opencode", MODEL)
    run_id = "run_a"
    from subcontractor.controller import RunState  # noqa: PLC0415

    run = RunState(run_id, "ses_1", tmp_path, "plan")
    controller._runs[run_id] = run
    messages: list[dict[str, Any]] = []

    async def request(_method: str, target: str, **_: Any) -> httpx.Response:  # noqa: ANN401
        if target.endswith("/message"):
            return _reply({"data": list(reversed(messages)), "cursor": {}})
        return _reply({"data": {} if target.endswith("active") else []})

    monkeypatch.setattr(controller, "_request", request)
    assert controller.inspect_run(run_id)["reply_offset"] is None
    for number, text in enumerate(["I will look at the file.", "\n\nIt is wrong: "]):
        messages.append(
            {
                "id": f"msg_{number}",
                "type": "assistant",
                "time": {"created": number},
                "content": [{"type": "text", "text": text}],
            }
        )
        await controller._poll(run)
    messages[1]["content"][0]["text"] += "10 means 1000%."
    await controller._poll(run)
    offset = controller.inspect_run(run_id)["reply_offset"]
    assert offset is not None
    assert run.result[offset:] == "It is wrong: 10 means 1000%."
