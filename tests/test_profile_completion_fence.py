"""Regression for stale native idle messages after accepting a resumed prompt."""

from __future__ import annotations

# pyright: reportPrivateUsage=false
import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _empty_job_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate turn-admission fences from native background job lifecycle."""
    monkeypatch.setattr(
        OpenCodeController, "_owned_background_jobs", AsyncMock(return_value=())
    )


def _reply(path: str, payload: dict[str, Any]) -> httpx.Response:
    """Construct a realistic native OpenCode response without starting a daemon."""
    return httpx.Response(
        200,
        json=payload,
        request=httpx.Request("GET", "http://127.0.0.1:1" + path),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_ids_cached", [True, False])
async def test_accepted_prompt_does_not_release_on_previous_turn_idle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    previous_ids_cached: bool,
) -> None:
    """Drive real message -> poll, with deliberately stale engine responses."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review profile", "Read source; do not modify")
    c = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "db" / "runs.sqlite3"
    )
    run = RunState(
        "run_resumed",
        "ses_resumed",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    if previous_ids_cached:
        run.seen_message_ids.update({"old_user", "old_idle"})
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(
        c,
        "_post_prompt",
        AsyncMock(
            return_value={
                "id": "input_new",
                "admittedSeq": 2,
                "sessionID": run.session_id,
                "timeCreated": 200,
                "delivery": "queue",
            }
        ),
    )
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))

    old_messages = [
        {
            "id": "old_user",
            "type": "user",
            "text": "prior task",
            "time": {"created": 100},
        },
        {
            "id": "old_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 110},
        },
    ]
    observed: list[dict[str, Any]] = list(old_messages)
    active = False

    async def native_response(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {"ses_resumed": "running"} if active else {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_resumed":
            return _reply(path, {"data": {"id": "ses_resumed", "outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(
                path,
                {"data": list(reversed(observed)), "cursor": {"next": None}},
            )
        msg = f"unexpected native call: {path}, {kwargs}"
        raise AssertionError(msg)

    monkeypatch.setattr(c, "_request", native_response)
    started = json.loads(await server.message_agent(run.run_id, "new task", "queue"))
    assert started["ok"] is True
    assert started["status"] == "running"
    assert run.awaiting_fresh_idle
    assert store.list_uses("reviewer")
    with pytest.raises(ValueError, match="unresolved"):
        ProfileStore(store.agent_dir).delete(
            "reviewer", expected_revision=1, confirm=True
        )

    observed += [
        {
            "id": "fresh_user",
            "type": "user",
            "text": "new task",
            "time": {"created": 205},
        },
        {
            "id": "fresh_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 210},
        },
    ]
    # Native messages can be visible while the process remains active.
    active = True
    await c._poll(run)
    assert run.phase == "running"
    assert run.fresh_idle_seen
    assert store.list_uses("reviewer")

    active = False
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert not run.awaiting_fresh_idle
    assert store.list_uses("reviewer") == []
    assert store.delete("reviewer", expected_revision=1, confirm=True)["deleted"]


@pytest.mark.asyncio
async def test_new_user_with_old_idle_does_not_confirm_resumed_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not treat an old idle timestamp as proof a newly admitted task ended."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "No edits")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_new",
        "ses_new",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_post_prompt", AsyncMock(return_value={"timeCreated": 500}))
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    messages = [
        {"id": "new_user", "type": "user", "text": "go", "time": {"created": 510}},
        {
            "id": "old_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 100},
        },
    ]

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_new":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(messages)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    response = json.loads(await server.message_agent(run.run_id, "go", "queue"))
    assert response["ok"] is True
    assert response["status"] == "running"
    assert run.fresh_post_user_seen
    assert not run.fresh_idle_seen
    assert len(store.list_uses("reviewer")) == 1


def test_completion_guard_survives_run_store_restart(tmp_path: Path) -> None:
    """A restart cannot reinterpret old success as completion of a new turn."""
    state = tmp_path / "durable" / "runs.sqlite3"
    first = OpenCodeController("opencode", "provider/model", state_path=state)
    run = RunState(
        "run_restart",
        "ses_restart",
        tmp_path,
        "mcp-reviewer",
        phase="running",
        managed_profile=True,
        awaiting_fresh_idle=True,
        fresh_post_user_seen=True,
        fresh_idle_seen=False,
        latest_admission_time=123456.0,
    )
    first._runs[run.run_id] = run
    first._persist(run)
    second = OpenCodeController("opencode", "provider/model", state_path=state)
    recovered = second._runs[run.run_id]
    assert recovered.managed_profile is True
    assert recovered.awaiting_fresh_idle is True
    assert recovered.fresh_post_user_seen is True
    assert recovered.fresh_idle_seen is False
    assert recovered.latest_admission_time == 123456.0


@pytest.mark.asyncio
async def test_confirmed_cancel_can_release_even_with_pending_idle_guard(
    tmp_path: Path,
) -> None:
    """Explicit confirmed cancellation does not need an emitted idle message."""
    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Safe", "Read")
    reservation = store.reserve_use("reviewer")
    assert reservation is not None
    reservation.bind("run_cancel", "ses_cancel")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_cancel",
        "ses_cancel",
        tmp_path,
        "mcp-reviewer",
        phase="cancelled",
        awaiting_fresh_idle=True,
        profile_use=reservation,
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    c._notify(run)
    await c.drain_profile_releases()
    assert store.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_second_queued_prompt_cannot_be_completed_by_first_turn_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An earlier queued turn's idle cannot release a later admitted message."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_queue",
        "ses_queue",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    run.seen_message_ids = {"old_user", "old_idle"}
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    admissions = {"first": 200, "second": 220}

    async def prompt(_sid: str, text: str, _delivery: str) -> dict[str, Any]:
        return {"timeCreated": admissions[text], "id": text}

    monkeypatch.setattr(c, "_post_prompt", prompt)
    messages: list[dict[str, Any]] = [
        {"id": "old_user", "type": "user", "text": "old", "time": {"created": 80}},
        {
            "id": "old_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 100},
        },
    ]

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_queue":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(messages)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    first = json.loads(await server.message_agent(run.run_id, "first", "queue"))
    assert first["status"] == "running"
    second = json.loads(await server.message_agent(run.run_id, "second", "queue"))
    assert second["status"] == "running"
    assert run.latest_admission_time == 220

    messages.extend(
        [
            {
                "id": "first_user",
                "type": "user",
                "text": "first",
                "time": {"created": 205},
            },
            {
                "id": "first_idle",
                "type": "idle",
                "outcome": "succeeded",
                "time": {"created": 225},
            },
        ]
    )
    await c._poll(run)
    assert run.phase == "running"
    assert run.awaiting_fresh_idle
    assert store.list_uses("reviewer")

    messages.extend(
        [
            {
                "id": "second_user",
                "type": "user",
                "text": "second",
                "time": {"created": 230},
            },
            {
                "id": "second_idle",
                "type": "idle",
                "outcome": "succeeded",
                "time": {"created": 240},
            },
        ]
    )
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert not store.list_uses("reviewer")


@pytest.mark.asyncio
async def test_poll_overlapping_prompt_request_cannot_acknowledge_old_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Polling during POST must not count a previous, previously unseen idle."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_overlap",
        "ses_overlap",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def delayed_prompt(
        session_id: str, text: str, delivery: str
    ) -> dict[str, Any]:
        assert (session_id, text, delivery) == ("ses_overlap", "next", "queue")
        entered.set()
        await proceed.wait()
        return {"timeCreated": 200, "id": "admitted_next"}

    monkeypatch.setattr(c, "_post_prompt", delayed_prompt)
    messages: list[dict[str, Any]] = [
        {
            "id": "old_user",
            "type": "user",
            "text": "previous",
            "time": {"created": 100},
        },
        {
            "id": "old_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 110},
        },
    ]

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_overlap":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(messages)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    task = asyncio.create_task(server.message_agent(run.run_id, "next", "queue"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    # This poll races the actual native POST and sees previously unobserved
    # messages. No admission acknowledgement has arrived yet.
    await c._poll(run)
    assert run.awaiting_fresh_idle
    assert not run.completion_admission_confirmed
    assert not run.fresh_post_user_seen
    assert not run.fresh_idle_seen
    assert store.list_uses("reviewer")

    proceed.set()
    response = json.loads(await task)
    assert response["ok"] is True
    assert response["status"] == "running"
    assert run.completion_admission_confirmed
    assert run.latest_admission_time == 200

    messages.extend(
        [
            {
                "id": "new_user",
                "type": "user",
                "text": "next",
                "time": {"created": 205},
            },
            {
                "id": "new_idle",
                "type": "idle",
                "outcome": "succeeded",
                "time": {"created": 211},
            },
        ]
    )
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert store.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_definitively_unconnected_prompt_restores_previous_completion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No-connect failure restores a completed turn and releases its lease."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_connect",
        "ses_connect",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(
        c, "_post_prompt", AsyncMock(side_effect=httpx.ConnectError("offline"))
    )
    response = json.loads(await server.message_agent(run.run_id, "retry", "queue"))
    assert response["ok"] is False
    assert "ConnectError" in response["error"]
    assert run.phase == "completed"
    assert run.awaiting_fresh_idle is False
    assert run.completion_admission_confirmed is False
    assert any(event["type"] == "prompt.not_dispatched" for event in run.activity)
    await c.drain_profile_releases()
    assert store.list_uses("reviewer") == []
    assert store.delete("reviewer", expected_revision=1, confirm=True)["deleted"]


@pytest.mark.asyncio
async def test_ambiguous_prompt_error_requires_fresh_native_completion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 502 may mean native acceptance; fence it until the new turn really ends."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_ambiguous",
        "ses_ambiguous",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    request = httpx.Request("POST", "http://localhost/api/session/ses_ambiguous/prompt")
    error = httpx.HTTPStatusError(
        "uncertain native result",
        request=request,
        response=httpx.Response(502, request=request),
    )
    monkeypatch.setattr(c, "_post_prompt", AsyncMock(side_effect=error))
    result = json.loads(await server.message_agent(run.run_id, "resume", "queue"))
    assert result["ok"] is False
    assert run.phase == "running"
    assert run.awaiting_fresh_idle is True
    assert run.completion_admission_confirmed is True
    assert any(event["type"] == "prompt.submission_uncertain" for event in run.activity)
    boundary = run.latest_admission_time
    assert boundary is not None
    assert boundary > 1_000_000_000_000
    assert store.list_uses("reviewer")
    with pytest.raises(ValueError, match="unresolved"):
        store.delete("reviewer", expected_revision=1, confirm=True)

    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    visible: list[dict[str, Any]] = [
        {
            "id": "old_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": int(boundary) - 1000},
        },
    ]

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_ambiguous":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(visible)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    await c._poll(run)
    assert run.phase == "running"
    assert store.list_uses("reviewer")
    visible.extend(
        [
            {
                "id": "fresh_user",
                "type": "user",
                "text": "resume",
                "time": {"created": int(boundary) + 10},
            },
            {
                "id": "fresh_idle",
                "type": "idle",
                "outcome": "succeeded",
                "time": {"created": int(boundary) + 30},
            },
        ]
    )
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert store.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_permission_reply_requires_idle_newer_than_reply_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unseen prior idle must not complete a just-approved permission turn."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_permission",
        "ses_permission",
        tmp_path,
        "mcp-reviewer",
        phase="needs_permission",
        managed_profile=True,
        pending_permissions={"p1": {"id": "p1", "sessionID": "ses_permission"}},
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    responded = False
    messages: list[dict[str, Any]] = []

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        nonlocal responded
        if method == "POST" and path.endswith("/p1/reply"):
            responded = True
            return _reply(path, {"data": {"ok": True}})
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith("/permission"):
            return _reply(
                path,
                {
                    "data": []
                    if responded
                    else [{"id": "p1", "sessionID": "ses_permission"}]
                },
            )
        if path.endswith(("/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_permission":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(messages)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    result = json.loads(await server.respond_agent(run.run_id, "p1", "once"))
    assert result["ok"] is True
    boundary = run.latest_admission_time
    assert boundary is not None
    assert boundary > 1_000_000_000_000
    assert run.awaiting_fresh_idle
    assert run.completion_admission_confirmed
    assert store.list_uses("reviewer")

    messages.append(
        {
            "id": "pre_reply_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": int(boundary) - 3000},
        }
    )
    await c._poll(run)
    assert run.phase == "running"
    assert not run.fresh_idle_seen
    assert store.list_uses("reviewer")
    messages.append(
        {
            "id": "post_reply_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": int(boundary) + 3000},
        }
    )
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert store.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_unconnected_permission_reply_restores_prior_fence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed connection never admits permission reply or strands its fence."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_permission_unconnected",
        "ses_permission_unconnected",
        tmp_path,
        "mcp-reviewer",
        phase="needs_permission",
        managed_profile=True,
        pending_permissions={
            "p1": {"id": "p1", "sessionID": "ses_permission_unconnected"}
        },
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        if method == "POST" and path.endswith("/p1/reply"):
            msg = "native is unreachable"
            raise httpx.ConnectError(msg)
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith("/permission"):
            return _reply(path, {"data": [{"id": "p1", "sessionID": run.session_id}]})
        if path.endswith(("/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == f"/api/session/{run.session_id}":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": [], "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    result = json.loads(await server.respond_agent(run.run_id, "p1", "once"))
    assert result["ok"] is False
    assert "ConnectError" in result["error"]
    assert run.phase == "needs_permission"
    assert run.awaiting_fresh_idle is False
    assert run.completion_admission_confirmed is False
    assert run.latest_admission_time is None
    assert "p1" in run.pending_permissions
    assert any(
        event["type"] == "permission.reply_not_dispatched" for event in run.activity
    )
    # The already-existing native permission is still live, so it must
    # retain its profile reservation until answered or cancelled.
    assert len(store.list_uses("reviewer")) == 1
    await c._poll(run)
    assert run.phase == "needs_permission"


@pytest.mark.asyncio
async def test_ambiguous_permission_reply_recovers_on_new_native_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A lost 502 response may still mean native acceptance: retain the lease."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_permission_uncertain",
        "ses_permission_uncertain",
        tmp_path,
        "mcp-reviewer",
        phase="needs_permission",
        managed_profile=True,
        pending_permissions={
            "p1": {"id": "p1", "sessionID": "ses_permission_uncertain"}
        },
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    submitted = False
    messages: list[dict[str, Any]] = []

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        nonlocal submitted
        if method == "POST" and path.endswith("/p1/reply"):
            submitted = True
            request = httpx.Request("POST", "http://localhost" + path)
            msg = "gateway 502 after native acceptance"
            raise httpx.HTTPStatusError(
                msg,
                request=request,
                response=httpx.Response(502, request=request),
            )
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith("/permission"):
            return _reply(
                path,
                {
                    "data": []
                    if submitted
                    else [{"id": "p1", "sessionID": run.session_id}]
                },
            )
        if path.endswith(("/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == f"/api/session/{run.session_id}":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(messages)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    result = json.loads(await server.respond_agent(run.run_id, "p1", "once"))
    assert result["ok"] is False
    assert "HTTPStatusError" in result["error"]
    assert run.awaiting_fresh_idle is True
    assert run.completion_admission_confirmed is True
    assert any(event["type"] == "permission.reply_uncertain" for event in run.activity)
    boundary = run.latest_admission_time
    assert boundary is not None
    assert len(store.list_uses("reviewer")) == 1

    messages.append(
        {
            "id": "stale_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": int(boundary) - 1000},
        }
    )
    await c._poll(run)
    assert run.phase == "running"
    assert len(store.list_uses("reviewer")) == 1
    messages.append(
        {
            "id": "new_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": int(boundary) + 1000},
        }
    )
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert store.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_cancelled_permission_reply_keeps_uncertain_native_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancelling the client cannot silently free a possibly accepted grant."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_permission_cancel",
        "ses_permission_cancel",
        tmp_path,
        "mcp-reviewer",
        phase="needs_permission",
        managed_profile=True,
        pending_permissions={"p1": {"id": "p1", "sessionID": "ses_permission_cancel"}},
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    entered = asyncio.Event()

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        if method == "POST" and path.endswith("/p1/reply"):
            entered.set()
            await asyncio.Event().wait()
            msg = "unreachable"
            raise AssertionError(msg)
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith("/permission"):
            return _reply(path, {"data": [{"id": "p1", "sessionID": run.session_id}]})
        if path.endswith(("/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == f"/api/session/{run.session_id}":
            return _reply(path, {"data": {"outcome": None}})
        if path.endswith("/message"):
            return _reply(path, {"data": [], "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    task = asyncio.create_task(server.respond_agent(run.run_id, "p1", "once"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert run.awaiting_fresh_idle is True
    assert run.completion_admission_confirmed is True
    assert any(event["type"] == "permission.reply_uncertain" for event in run.activity)
    assert len(store.list_uses("reviewer")) == 1


@pytest.mark.asyncio
async def test_native_accepted_user_id_is_authoritative_over_admission_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Native v2 returns a user message with an id, not timeCreated.

    Its message row can have a slightly earlier time than the admitted
    response, so timestamps alone are not a safe identity check.
    """
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_native_id",
        "ses_native_id",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    c._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(c, "_refresh_children", AsyncMock(return_value=True))
    monkeypatch.setattr(
        c,
        "_post_prompt",
        AsyncMock(
            return_value={
                "type": "user",
                "id": "msg_new_input",
                "sessionID": run.session_id,
                "time": {"created": 220},
                "delivery": "queue",
            }
        ),
    )
    visible: list[dict[str, Any]] = [
        {"id": "old_user", "type": "user", "time": {"created": 100}},
        {
            "id": "old_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 200},
        },
    ]

    async def native_response(
        method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        assert method == "GET"
        if path == "/api/session/active":
            return _reply(path, {"data": {}})
        if path.endswith(("/permission", "/form", "/inbox")):
            return _reply(path, {"data": []})
        if path == "/api/session/ses_native_id":
            return _reply(path, {"data": {"outcome": "succeeded"}})
        if path.endswith("/message"):
            return _reply(path, {"data": list(reversed(visible)), "cursor": {}})
        raise AssertionError(path)

    monkeypatch.setattr(c, "_request", native_response)
    response = json.loads(await server.message_agent(run.run_id, "new input", "queue"))
    assert response["ok"] is True
    assert response["status"] == "running"
    assert run.admitted_user_message_id == "msg_new_input"
    assert not run.fresh_post_user_seen
    assert store.list_uses("reviewer")
    # A different new user message, even if timestamp-qualified, is not
    # the exact native input that this dispatch admitted.
    visible += [
        {"id": "other_user", "type": "user", "time": {"created": 230}},
        {
            "id": "other_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 235},
        },
    ]
    await c._poll(run)
    assert run.phase == "running"
    assert not run.fresh_post_user_seen

    # The exact admitted ID is authoritative even if its row time is
    # earlier than the admission response (server internal write order).
    visible += [
        {"id": "msg_new_input", "type": "user", "time": {"created": 215}},
        {
            "id": "new_idle",
            "type": "idle",
            "outcome": "succeeded",
            "time": {"created": 250},
        },
    ]
    await c._poll(run)
    await c.drain_profile_releases()
    assert run.phase == "completed"
    assert store.list_uses("reviewer") == []


def test_admitted_user_identity_survives_run_store_restart(tmp_path: Path) -> None:
    """After restarting MCP, the accepted user ID is still the fence anchor."""
    state = tmp_path / "durable" / "runs.sqlite3"
    first = OpenCodeController("opencode", "provider/model", state_path=state)
    run = RunState(
        "run_native_restart",
        "ses_native_restart",
        tmp_path,
        "mcp-reviewer",
        phase="running",
        managed_profile=True,
        awaiting_fresh_idle=True,
        completion_admission_confirmed=True,
        latest_admission_time=220.0,
        admitted_user_message_id="msg_restart_input",
        admitted_user_message_time=215.0,
        fresh_post_user_seen=True,
    )
    first._runs[run.run_id] = run
    first._persist(run)
    second = OpenCodeController("opencode", "provider/model", state_path=state)
    recovered = second._runs[run.run_id]
    assert recovered.admitted_user_message_id == "msg_restart_input"
    assert recovered.admitted_user_message_time == 215.0
    assert recovered.awaiting_fresh_idle is True


@pytest.mark.asyncio
async def test_a_second_reply_to_the_same_permission_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One in-flight reply owns its permission id until the request returns."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_reply_race",
        "ses_reply_race",
        tmp_path,
        "plan",
        phase="needs_permission",
        pending_permissions={"p1": {"id": "p1", "sessionID": "ses_reply_race"}},
    )
    c._runs[run.run_id] = run
    entered = asyncio.Event()
    release = asyncio.Event()
    requests: list[str] = []

    async def poll(_run: RunState) -> None:
        return None

    async def native_response(
        _method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        requests.append(path)
        entered.set()
        await release.wait()
        return _reply(path, {"data": {}})

    monkeypatch.setattr(c, "_poll", poll)
    monkeypatch.setattr(c, "_request", native_response)

    first = asyncio.create_task(c.reply_permission(run.run_id, "p1", "once"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    second = await c.reply_permission(run.run_id, "p1", "reject")
    assert second == {
        "ok": False,
        "run_id": run.run_id,
        "error": "permission request is already being answered",
    }
    assert requests == [f"/api/session/{run.session_id}/permission/p1/reply"]

    release.set()
    result = await asyncio.wait_for(first, timeout=1)
    assert result == {
        "ok": True,
        "run_id": run.run_id,
        "permission_id": "p1",
        "response": "once",
    }
    assert run.replying == set()
    assert "p1" not in run.pending_permissions


@pytest.mark.asyncio
async def test_a_failed_reply_releases_the_permission_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A connection failure clears the in-flight mark, so a retry can dispatch."""
    c = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_reply_retry",
        "ses_reply_retry",
        tmp_path,
        "plan",
        phase="needs_permission",
        pending_permissions={"p1": {"id": "p1", "sessionID": "ses_reply_retry"}},
    )
    c._runs[run.run_id] = run
    attempts: list[str] = []

    async def poll(_run: RunState) -> None:
        return None

    async def native_response(
        _method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        attempts.append(path)
        if len(attempts) == 1:
            msg = "native is unreachable"
            raise httpx.ConnectError(msg)
        return _reply(path, {"data": {}})

    monkeypatch.setattr(c, "_poll", poll)
    monkeypatch.setattr(c, "_request", native_response)

    with pytest.raises(httpx.ConnectError):
        await c.reply_permission(run.run_id, "p1", "once")
    assert run.replying == set()
    assert "p1" in run.pending_permissions
    assert run.phase == "needs_permission"

    retry = await c.reply_permission(run.run_id, "p1", "reject")
    assert retry["ok"] is True
    assert len(attempts) == 2
    assert run.replying == set()
    assert "p1" not in run.pending_permissions


def _permission_pair_run(tmp_path: Path) -> RunState:
    return RunState(
        "run_reply_pair",
        "ses_reply_pair",
        tmp_path,
        "plan",
        phase="needs_permission",
        pending_permissions={
            "p1": {"id": "p1", "sessionID": "ses_reply_pair"},
            "p2": {"id": "p2", "sessionID": "ses_reply_pair"},
        },
    )


@pytest.mark.asyncio
async def test_two_permissions_on_one_run_reply_one_after_another(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Different permission ids do not share the in-flight mark.

    The second reply is not refused; it waits for the first, because both
    resume the same turn and share one completion fence.
    """
    c = OpenCodeController("opencode", "provider/model")
    run = _permission_pair_run(tmp_path)
    c._runs[run.run_id] = run
    release = asyncio.Event()
    first_entered = asyncio.Event()
    requests: list[str] = []

    async def poll(_run: RunState) -> None:
        return None

    async def native_response(
        _method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        requests.append(path)
        first_entered.set()
        await release.wait()
        return _reply(path, {"data": {}})

    monkeypatch.setattr(c, "_poll", poll)
    monkeypatch.setattr(c, "_request", native_response)

    pair = [
        asyncio.create_task(c.reply_permission(run.run_id, "p1", "once")),
        asyncio.create_task(c.reply_permission(run.run_id, "p2", "reject")),
    ]
    await asyncio.wait_for(first_entered.wait(), timeout=1)
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(requests) == 1
    assert run.replying == {"p1", "p2"}
    release.set()
    results = await asyncio.wait_for(asyncio.gather(*pair), timeout=1)
    assert [result["ok"] for result in results] == [True, True]
    assert sorted(requests) == [
        f"/api/session/{run.session_id}/permission/p1/reply",
        f"/api/session/{run.session_id}/permission/p2/reply",
    ]
    assert run.replying == set()
    assert run.pending_permissions == {}
    assert run.completion_admission_confirmed


@pytest.mark.asyncio
async def test_undispatched_reply_keeps_an_earlier_reply_confirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed second reply restores the first reply's fence, not an open one.

    When both were in flight together, the second captured the first's
    unconfirmed fence and put it back, so the run never completed.
    """
    c = OpenCodeController("opencode", "provider/model")
    run = _permission_pair_run(tmp_path)
    c._runs[run.run_id] = run
    release = asyncio.Event()
    first_entered = asyncio.Event()

    async def poll(_run: RunState) -> None:
        return None

    async def native_response(
        _method: str,
        path: str,
        **_kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        if path.endswith("/p2/reply"):
            message = "connection refused"
            raise httpx.ConnectError(message)
        first_entered.set()
        await release.wait()
        return _reply(path, {"data": {}})

    monkeypatch.setattr(c, "_poll", poll)
    monkeypatch.setattr(c, "_request", native_response)

    first = asyncio.create_task(c.reply_permission(run.run_id, "p1", "once"))
    await asyncio.wait_for(first_entered.wait(), timeout=1)
    second = asyncio.create_task(c.reply_permission(run.run_id, "p2", "reject"))
    for _ in range(10):
        await asyncio.sleep(0)
    release.set()
    assert (await asyncio.wait_for(first, timeout=1))["ok"]
    with pytest.raises(httpx.ConnectError):
        await asyncio.wait_for(second, timeout=1)
    assert run.completion_admission_confirmed
    assert run.awaiting_fresh_idle
    assert run.inflight_controls == 0
    assert list(run.pending_permissions) == ["p2"]
    assert run.replying == set()
