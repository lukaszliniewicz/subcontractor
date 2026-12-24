# pyright: reportPrivateUsage=false
# White-box seams: the run table, request transport and child discovery.
"""OpenCode question forms: the needs_input phase and its shared answer path."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from subcontractor import dashboard
from subcontractor.controller import OpenCodeController, RunState, _pending_input
from subcontractor.dashboard import (
    LoginKeeper,
    build_dashboard_app,
    session_cookie_name,
)
from subcontractor.operations import DEFAULT_DISMISS_MESSAGE, RunOperations
from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

ROOT = "ses_root"
CHILD = "ses_child"
RUN = "run_0f0f"
PORT = 8097
ORIGIN = f"http://{dashboard.DASHBOARD_HOST}:{PORT}"


def question_form(form_id: str, session_id: str = ROOT) -> dict[str, Any]:
    """Return a form shaped like the one OpenCode's question tool creates."""
    return {
        "id": form_id,
        "sessionID": session_id,
        "title": "Questions",
        "metadata": {"kind": "question", "tool": {"messageID": "msg_1", "id": "c1"}},
        "fields": [
            {
                "key": "q0",
                "title": "Database",
                "description": "Which database should I use?",
                "type": "string",
                "options": [
                    {"value": "Postgres", "label": "Postgres", "description": "SQL"},
                    {"value": "SQLite", "label": "SQLite"},
                ],
                "custom": True,
            },
            {
                "key": "q1",
                "title": "Features",
                "description": "Which features?",
                "type": "multiselect",
                "options": [
                    {"value": "auth", "label": "auth"},
                    {"value": "api", "label": "api"},
                ],
                "custom": True,
            },
        ],
    }


def _response(
    method: str, path: str, status: int, payload: object = None
) -> httpx.Response:
    request = httpx.Request(method, f"http://127.0.0.1:1{path}")
    if payload is None:
        return httpx.Response(status, request=request)
    return httpx.Response(status, json=payload, request=request)


class FormBackend:
    """Native v2 routes for one root session and its children, with forms."""

    def __init__(self) -> None:
        """Start with an active root session that asks nothing."""
        self.forms: dict[str, list[dict[str, Any]]] = {}
        self.permissions: dict[str, list[dict[str, Any]]] = {}
        self.active: set[str] = {ROOT}
        self.messages: list[dict[str, Any]] = []
        self.outcome: str | None = None
        self.settles: list[tuple[str, str, Any, Any]] = []
        self.form_reads = 0
        self.settle_gate: asyncio.Event | None = None
        self.settle_entered = asyncio.Event()
        self.settle_failure: tuple[int, dict[str, Any]] | None = None
        self.settle_exception: Exception | None = None
        self.settle_removes_form = True
        self.form_route_status: int | None = None
        self.message_gate: asyncio.Event | None = None

    async def request(  # noqa: C901, PLR0911 - one return per fake route
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - mirrors _request
    ) -> httpx.Response:
        """Answer one controller request from the current fake state."""
        del timeout
        parts = path.strip("/").split("/")
        if method in {"POST", "DELETE"} and "form" in parts:
            return await self._settle(method, path, parts, body, params)
        assert method == "GET", path
        if path == "/api/session/active":
            return _response(method, path, 200, {"data": dict.fromkeys(self.active)})
        if path == "/api/experimental/job":
            return _response(method, path, 200, {"data": []})
        session_id = parts[2]
        suffix = parts[3] if len(parts) > 3 else None
        if suffix == "form":
            self.form_reads += 1
            if self.form_route_status is not None:
                response = _response(method, path, self.form_route_status, {})
                response.raise_for_status()
            return _response(
                method, path, 200, {"data": list(self.forms.get(session_id, []))}
            )
        if suffix == "permission":
            data = list(self.permissions.get(session_id, []))
            return _response(method, path, 200, {"data": data})
        if suffix == "inbox":
            return _response(method, path, 200, {"data": []})
        if suffix == "message":
            if self.message_gate is not None:
                await self.message_gate.wait()
            data = list(reversed(self.messages))
            return _response(method, path, 200, {"data": data, "cursor": {}})
        if suffix is None:
            data = {"id": session_id, "outcome": self.outcome}
            return _response(method, path, 200, {"data": data})
        raise AssertionError(path)

    async def _settle(
        self,
        method: str,
        path: str,
        parts: list[str],
        body: dict[str, Any] | None,
        params: dict[str, str] | None,
    ) -> httpx.Response:
        session_id, form_id = parts[2], parts[4]
        self.settles.append((method, path, body, params))
        self.settle_entered.set()
        if self.settle_gate is not None:
            await self.settle_gate.wait()
        if self.settle_removes_form:
            self.forms[session_id] = [
                form for form in self.forms.get(session_id, []) if form["id"] != form_id
            ]
        if self.settle_exception is not None:
            raise self.settle_exception
        if self.settle_failure is not None:
            status, payload = self.settle_failure
            response = _response(method, path, status, payload)
            response.raise_for_status()
        return _response(method, path, 204)


def _controller(
    tmp_path: Path,
    backend: FormBackend,
    **run_fields: Any,  # noqa: ANN401 - forwarded to RunState
) -> tuple[OpenCodeController, RunState]:
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(RUN, ROOT, tmp_path, "plan", **run_fields)
    controller._runs[run.run_id] = run
    controller._session_to_run[ROOT] = run.run_id
    controller._request = backend.request  # type: ignore[method-assign]
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return controller, run


def _operations(controller: OpenCodeController, tmp_path: Path) -> RunOperations:
    return RunOperations(controller, ProfileStore(tmp_path / "profiles"))


def _activity(run: RunState, kind: str) -> list[dict[str, Any]]:
    return [entry.get("data", {}) for entry in run.activity if entry["type"] == kind]


@contextlib.asynccontextmanager
async def _signed_in_client(
    operations: RunOperations, tmp_path: Path
) -> AsyncGenerator[httpx.AsyncClient]:
    keeper = LoginKeeper(tmp_path / dashboard.LOGIN_URL_FILENAME, f"{ORIGIN}/")
    app = build_dashboard_app(operations, keeper=keeper, port=PORT, meta={})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN
    ) as client:
        nonce = parse_qs(urlsplit(keeper.issue_link()).query)["nonce"][0]
        response = await client.get(f"/login?nonce={nonce}")
        assert response.status_code == 303
        assert session_cookie_name(PORT) in response.cookies
        yield client


def _bind_server(
    monkeypatch: pytest.MonkeyPatch, controller: OpenCodeController, tmp_path: Path
) -> Any:  # noqa: ANN401 - the server module
    from subcontractor import server  # noqa: PLC0415 - import after the hermetic environment

    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(server, "PROFILE_STORE", ProfileStore(tmp_path / "profiles"))
    return server


# ---------------------------------------------------------------- polling


@pytest.mark.asyncio
async def test_a_root_question_moves_the_run_to_needs_input(tmp_path: Path) -> None:
    """The question tool keeps the session active; the form decides the phase."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)

    await controller._poll(run)

    snapshot = controller.get(RUN)
    assert snapshot["status"] == "needs_input"
    assert snapshot["ok"] is True
    [entry] = snapshot["pending_inputs"]
    assert entry["id"] == "frm_1"
    assert entry["session_id"] == ROOT
    assert entry["kind"] == "question"
    assert entry["title"] == "Questions"
    assert [field["key"] for field in entry["fields"]] == ["q0", "q1"]
    assert entry["fields"][0]["options"][0] == {
        "value": "Postgres",
        "label": "Postgres",
        "description": "SQL",
    }
    assert entry["fields"][1]["type"] == "multiselect"
    assert entry["fields"][1]["custom"] is True
    assert "truncated" not in entry
    assert _activity(run, "input.requested") == [
        {"id": "frm_1", "kind": "question", "session_id": ROOT}
    ]
    observed = controller.observe()["runs"][0]
    assert observed["phase"] == "needs_input"
    assert observed["pending_input_count"] == 1
    assert controller.inspect_run(RUN)["inputs"] == snapshot["pending_inputs"]
    assert controller.observe()["service"]["capacity"]["occupied"] == 1


@pytest.mark.asyncio
async def test_a_child_question_is_surfaced_at_the_root(tmp_path: Path) -> None:
    """A subagent's question blocks the root run and names its own session."""
    backend = FormBackend()
    backend.active = {CHILD}
    backend.forms[CHILD] = [question_form("frm_child", CHILD)]
    controller, run = _controller(tmp_path, backend, child_sessions={CHILD})

    await controller._poll(run)

    assert run.phase == "needs_input"
    assert run.pending_inputs["frm_child"]["session_id"] == CHILD

    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_child", {"q0": "SQLite"}
    )
    assert result["ok"] is True
    assert backend.settles == [
        (
            "POST",
            f"/api/session/{CHILD}/form/frm_child/reply",
            {"answer": {"q0": "SQLite"}},
            None,
        )
    ]


@pytest.mark.asyncio
async def test_a_permission_outranks_a_question(tmp_path: Path) -> None:
    """needs_permission > needs_input > running, with both requests visible."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    backend.permissions[ROOT] = [{"id": "per_1", "action": "bash"}]
    controller, run = _controller(tmp_path, backend)

    await controller._poll(run)
    snapshot = controller.get(RUN)
    assert snapshot["status"] == "needs_permission"
    assert [item["id"] for item in snapshot["pending_inputs"]] == ["frm_1"]

    backend.permissions[ROOT] = []
    run.child_permission_refresh_at = 0.0
    await controller._poll(run)
    assert run.phase == "needs_input"

    backend.forms[ROOT] = []
    await controller._poll(run)
    assert run.phase == "running"
    assert _activity(run, "input.resolved") == [
        {"id": "frm_1", "outcome": "no_longer_pending"}
    ]


@pytest.mark.asyncio
async def test_unreadable_forms_keep_the_known_input(tmp_path: Path) -> None:
    """A failed form read warns and keeps the request instead of dropping it."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    backend.form_route_status = 500
    await controller._poll(run)
    assert run.phase == "needs_input"
    assert "frm_1" in run.pending_inputs
    assert run.warning == "root input requests unavailable"

    # A 404 from the form route alone means this OpenCode has no forms.
    backend.form_route_status = 404
    await controller._poll(run)
    assert run.pending_inputs == {}
    assert run.warning is None


def test_form_descriptions_are_bounded() -> None:
    """Unknown properties go; oversized keys, values and URLs drop and flag."""
    form = {
        "id": "frm_big",
        "title": "Sign in",
        "metadata": {"kind": "mcp-elicitation", "server": "github", "message": "Go"},
        "fields": [
            {
                "key": "auth",
                "type": "external",
                "url": "https://example.test/auth?x=1",
                "title": "Open",
                "surprise": "dropped",
            },
            {
                "key": "pick",
                "type": "string",
                "hidden": True,
                "description": "d" * 5000,
                "options": [
                    {"value": "v" * 5000, "label": "too long"},
                    {"value": "ok", "label": "fine"},
                ],
            },
            {"key": "bad", "type": "mystery"},
            *({"key": f"f{index}", "type": "boolean"} for index in range(40)),
        ],
    }
    entry = _pending_input(form, CHILD)
    assert entry is not None
    assert entry["session_id"] == CHILD
    assert entry["server"] == "github"
    assert entry["message"] == "Go"
    assert entry["truncated"] is True
    assert entry["fields"][0] == {
        "key": "auth",
        "type": "external",
        "url": "https://example.test/auth?x=1",
        "title": "Open",
    }
    pick = entry["fields"][1]
    assert pick["hidden"] is True
    assert len(pick["description"]) == 4000
    assert pick["options"] == [{"value": "ok", "label": "fine"}]
    assert len(entry["fields"]) == 32
    assert all(field["key"] != "bad" for field in entry["fields"])
    assert _pending_input({"title": "no id"}, ROOT) is None


def test_hostile_form_json_is_described_without_raising() -> None:
    """Untrusted JSON of the wrong shape is dropped, never raised on."""
    hostile: dict[str, Any] = {
        "id": "frm_odd",
        "title": ["not", "text"],
        "metadata": ["not", "a", "dict"],
        "fields": [
            {"key": "a", "type": ["string", "null"]},
            {"key": ["x"], "type": "string"},
            {
                "key": "b",
                "type": "number",
                "minimum": {"x": 1},
                "maximum": 10**400,
                "default": {"y": 2},
            },
            {
                "key": "c",
                "type": "string",
                "options": {"value": "x"},
                "when": [
                    {"key": "b", "op": {"eq": 1}, "value": 1},
                    {"key": "b", "op": "eq", "value": [1]},
                    {"key": "b", "op": "eq", "value": 10**400},
                    "junk",
                ],
            },
            {
                "key": "d",
                "type": "multiselect",
                "options": [None, "x", {"value": ["v"]}, {"value": "ok", "label": {}}],
                "default": [["nested"]],
            },
            "not a field",
        ],
    }

    assert _pending_input(hostile, ROOT) == {
        "id": "frm_odd",
        "session_id": ROOT,
        "kind": "form",
        "title": "",
        "fields": [
            {"key": "b", "type": "number"},
            {"key": "c", "type": "string", "options": []},
            {
                "key": "d",
                "type": "multiselect",
                "options": [{"value": "ok", "label": "ok"}],
            },
        ],
        "truncated": True,
    }
    assert _pending_input({"id": ["frm"]}, ROOT) is None
    assert _pending_input(["frm"], ROOT) is None


@pytest.mark.asyncio
async def test_a_hostile_form_does_not_stop_polling(tmp_path: Path) -> None:
    """One malformed form leaves the run, and its sound forms, observable."""
    backend = FormBackend()
    backend.forms[ROOT] = [
        {"id": "frm_odd", "fields": [{"key": "a", "type": ["string"]}]},
        {"id": {"nested": True}},
        question_form("frm_1"),
    ]
    controller, run = _controller(tmp_path, backend)

    await controller._poll(run)

    assert run.phase == "needs_input"
    assert list(run.pending_inputs) == ["frm_odd", "frm_1"]
    assert run.pending_inputs["frm_odd"]["fields"] == []
    assert controller.observe()["service"]["capacity"]["occupied"] == 1


def test_a_form_is_bounded_as_a_whole() -> None:
    """Per-item caps alone allowed tens of megabytes; the form now has a budget."""
    text = "t" * 4000
    form = {
        "id": "frm_wide",
        "title": text,
        "fields": [
            {
                "key": f"f{index}",
                "type": "multiselect",
                "description": text,
                "options": [
                    {"value": text, "label": text, "description": text}
                    for _ in range(100)
                ],
            }
            for index in range(32)
        ],
    }

    entry = _pending_input(form, ROOT)

    assert entry is not None
    assert entry["truncated"] is True
    assert entry["title"] == text
    assert entry["fields"][0]["description"] == text
    assert len(json.dumps(entry)) < 100_000


@pytest.mark.asyncio
async def test_pending_inputs_are_capped_and_keep_their_place(
    tmp_path: Path,
) -> None:
    """A flood of forms shows the first sixteen, known ones first, and warns."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form(f"frm_{index:02d}") for index in range(20)]
    controller, run = _controller(tmp_path, backend)

    await controller._poll(run)
    assert list(run.pending_inputs) == [f"frm_{index:02d}" for index in range(16)]
    assert run.warning is not None
    assert "20 input requests pending; showing the first 16" in run.warning

    # A newcomer listed first waits; the known ones keep their place.
    backend.forms[ROOT] = [question_form("frm_new"), *backend.forms[ROOT][1:]]
    await controller._poll(run)
    assert list(run.pending_inputs) == [
        *(f"frm_{index:02d}" for index in range(1, 16)),
        "frm_new",
    ]


# ---------------------------------------------------------------- answering


@pytest.mark.asyncio
async def test_answers_are_posted_and_resume_the_turn(tmp_path: Path) -> None:
    """The answer body is OpenCode's; blank answers are left out."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_1", {"q0": "MySQL", "q1": ["auth", " "], "q9": ""}
    )

    assert result == {
        "ok": True,
        "run_id": RUN,
        "input_id": "frm_1",
        "action": "answered",
        "status": "running",
    }
    assert backend.settles == [
        (
            "POST",
            f"/api/session/{ROOT}/form/frm_1/reply",
            {"answer": {"q0": "MySQL", "q1": ["auth"]}},
            None,
        )
    ]
    assert run.pending_inputs == {}
    assert _activity(run, "input.resolved") == [{"id": "frm_1", "outcome": "answered"}]
    # The same turn resumes, so completion needs a fresh idle after the answer.
    assert run.awaiting_fresh_idle is True
    assert run.fresh_post_user_seen is True
    assert run.completion_admission_confirmed is True
    assert run.answering == set()


@pytest.mark.parametrize(
    ("message", "sent"),
    [
        (None, DEFAULT_DISMISS_MESSAGE),
        ("  ", DEFAULT_DISMISS_MESSAGE),
        ("Use X.", "Use X."),
    ],
    ids=["default", "blank", "custom"],
)
@pytest.mark.asyncio
async def test_dismissal_cancels_the_form_with_a_message(
    tmp_path: Path, message: str | None, sent: str
) -> None:
    """Dismissing tells the agent why, so it carries on rather than stopping."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_1", dismiss=True, message=message
    )

    assert result["ok"] is True
    assert result["action"] == "dismissed"
    assert backend.settles == [
        ("DELETE", f"/api/session/{ROOT}/form/frm_1", None, {"message": sent})
    ]
    assert _activity(run, "input.resolved") == [{"id": "frm_1", "outcome": "dismissed"}]


@pytest.mark.asyncio
async def test_an_already_settled_form_is_dropped_and_refreshed(
    tmp_path: Path,
) -> None:
    """Someone else answered first: nothing resumed, so the fence is restored."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)
    backend.settle_failure = (
        409,
        {
            "_tag": "FormAlreadySettledError",
            "id": "frm_1",
            "message": "Form already settled: frm_1",
        },
    )
    reads_before = backend.form_reads

    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_1", {"q0": "SQLite"}
    )

    assert result["ok"] is False
    assert result["settled"] is True
    assert "already answered or dismissed elsewhere" in result["error"]
    assert result["status"] == "running"
    assert run.pending_inputs == {}
    assert _activity(run, "input.resolved") == [
        {"id": "frm_1", "outcome": "already_settled"}
    ]
    assert run.awaiting_fresh_idle is False
    assert run.completion_admission_confirmed is False
    # One read before dispatch, one refresh after the refusal.
    assert backend.form_reads >= reads_before + 2


@pytest.mark.asyncio
async def test_opencode_refusing_an_answer_keeps_the_question(tmp_path: Path) -> None:
    """An invalid answer changes nothing: OpenCode's reason is passed back."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    backend.settle_removes_form = False
    backend.settle_failure = (
        400,
        {
            "_tag": "FormInvalidAnswerError",
            "id": "frm_1",
            "message": "Invalid option for form field: q0",
        },
    )
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_1", {"q0": "Oracle"}
    )

    assert result["ok"] is False
    assert "settled" not in result
    assert result["error"] == (
        "OpenCode refused the answer: Invalid option for form field: q0"
    )
    assert result["status"] == "needs_input"
    assert "frm_1" in run.pending_inputs
    assert run.awaiting_fresh_idle is False
    assert _activity(run, "input.resolved") == []


@pytest.mark.asyncio
async def test_an_uncertain_answer_keeps_the_fence_and_logs_the_outcome(
    tmp_path: Path,
) -> None:
    """A timeout may follow acceptance: keep waiting for a fresh idle."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)
    backend.settle_gate = asyncio.Event()
    backend.settle_exception = httpx.ReadTimeout("slow")

    answering = asyncio.create_task(
        _operations(controller, tmp_path).answer(RUN, "frm_1", {"q0": "SQLite"})
    )
    await asyncio.wait_for(backend.settle_entered.wait(), timeout=2)
    # OpenCode settled the form; a poll sees it go while the reply hangs.
    backend.forms[ROOT] = []
    await controller._poll(run)
    assert _activity(run, "input.resolved") == []
    backend.settle_gate.set()
    result = await asyncio.wait_for(answering, timeout=2)

    assert result["ok"] is False
    assert result["error"].startswith("ReadTimeout")
    assert run.awaiting_fresh_idle is True
    assert run.completion_admission_confirmed is True
    assert run.warning is not None
    assert "input answer uncertain: ReadTimeout" in run.warning
    assert _activity(run, "input.answer_uncertain") == [
        {"id": "frm_1", "error_type": "ReadTimeout"}
    ]
    assert _activity(run, "input.resolved") == [
        {"id": "frm_1", "outcome": "no_longer_pending"}
    ]


class _SplitBackend(FormBackend):
    """Settles ``frm_1`` as configured but refuses any answer to ``frm_2``."""

    async def _settle(
        self,
        method: str,
        path: str,
        parts: list[str],
        body: dict[str, Any] | None,
        params: dict[str, str] | None,
    ) -> httpx.Response:
        if parts[4] != "frm_2":
            return await super()._settle(method, path, parts, body, params)
        self.settles.append((method, path, body, params))
        payload = {
            "_tag": "FormInvalidAnswerError",
            "id": "frm_2",
            "message": "Invalid option for form field: q0",
        }
        response = _response(method, path, 400, payload)
        response.raise_for_status()
        raise AssertionError(path)


@pytest.mark.asyncio
async def test_a_refused_answer_keeps_an_earlier_answer_confirmed(
    tmp_path: Path,
) -> None:
    """Two forms answered together: a refusal must not reopen the fence.

    The second attempt once captured the first attempt's unconfirmed fence
    and put it back, so the run never completed after the agent finished.
    """
    backend = _SplitBackend()
    backend.forms[ROOT] = [question_form("frm_1"), question_form("frm_2")]
    backend.settle_gate = asyncio.Event()
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)
    operations = _operations(controller, tmp_path)

    first = asyncio.create_task(operations.answer(RUN, "frm_1", {"q0": "SQLite"}))
    await asyncio.wait_for(backend.settle_entered.wait(), timeout=2)
    second = asyncio.create_task(operations.answer(RUN, "frm_2", {"q0": "Oracle"}))
    for _ in range(10):
        await asyncio.sleep(0)
    # One resuming dispatch at a time: the second waits for the first.
    assert len(backend.settles) == 1
    backend.settle_gate.set()
    answered, refused = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)

    assert answered["ok"] is True
    assert refused["ok"] is False
    assert refused["error"].startswith("OpenCode refused the answer")
    assert list(run.pending_inputs) == ["frm_2"]
    assert run.awaiting_fresh_idle is True
    assert run.completion_admission_confirmed is True
    assert run.inflight_controls == 0
    assert run.answering == set()

    # The agent finishes after the first answer: the run can complete.
    backend.forms[ROOT] = []
    backend.active = set()
    created = int(time.time() * 1000) + 60_000
    backend.messages = [{"id": "m1", "type": "idle", "time": {"created": created}}]
    await controller._poll(run)
    assert run.phase == "completed"


@pytest.mark.asyncio
async def test_an_undispatched_answer_leaves_a_cancellation_alone(
    tmp_path: Path,
) -> None:
    """Restoring the fence after a failed dispatch never restores the phase."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    backend.settle_removes_form = False
    backend.settle_gate = asyncio.Event()
    backend.settle_exception = httpx.ConnectError("refused")
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    answering = asyncio.create_task(
        _operations(controller, tmp_path).answer(RUN, "frm_1", {"q0": "SQLite"})
    )
    await asyncio.wait_for(backend.settle_entered.wait(), timeout=2)
    run.phase = "cancel_unconfirmed"
    backend.settle_gate.set()
    result = await asyncio.wait_for(answering, timeout=2)

    assert result["ok"] is False
    assert result["error"].startswith("ConnectError")
    assert run.phase == "cancel_unconfirmed"
    assert run.awaiting_fresh_idle is False
    assert run.inflight_controls == 0
    assert _activity(run, "input.answer_not_dispatched") == [
        {"id": "frm_1", "error_type": "ConnectError"}
    ]


@pytest.mark.parametrize(
    ("answers", "kwargs", "error"),
    [
        ({}, {}, "at least one field"),
        ({"q0": "  ", "q1": []}, {}, "at least one field"),
        ({"q7": "x"}, {}, "unknown field q7; this form has q0, q1"),
        ({"q0": {"nested": 1}}, {}, "must be text, a list of texts"),
        ({"q0": float("nan")}, {}, "finite number"),
        ({"q0": 2**53}, {}, "too large a number"),
        ({"q0": 10**400}, {}, "too large a number"),
        ({"q1": ["ok", 3]}, {}, "list of at most"),
        (["q0"], {}, "must be an object"),
        (None, {}, "answers are required"),
        ({"q0": "x"}, {"dismiss": True}, "not both"),
        ({"q0": "x"}, {"message": "hello"}, "only sent when dismissing"),
        (None, {"dismiss": True, "message": "m" * 4001}, "at most 4000"),
    ],
    ids=[
        "empty",
        "blank",
        "unknown-key",
        "nested",
        "nan",
        "unsafe-integer",
        "huge-integer",
        "mixed-list",
        "not-object",
        "missing",
        "both",
        "message-without-dismiss",
        "long-message",
    ],
)
@pytest.mark.asyncio
async def test_answers_are_checked_before_dispatch(
    tmp_path: Path, answers: object, kwargs: dict[str, Any], error: str
) -> None:
    """Malformed answers never reach OpenCode, which accepts even ``{}``."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_1", answers, **kwargs
    )

    assert result["ok"] is False
    assert error in result["error"]
    assert backend.settles == []
    assert run.phase == "needs_input"


@pytest.mark.asyncio
async def test_an_unknown_input_is_refused(tmp_path: Path) -> None:
    """Answering a form the run does not have sends nothing."""
    backend = FormBackend()
    controller, _ = _controller(tmp_path, backend)
    result = await _operations(controller, tmp_path).answer(
        RUN, "frm_none", {"q0": "x"}
    )
    assert result["ok"] is False
    assert result["error"].startswith("input request not found")
    assert backend.settles == []


@pytest.mark.asyncio
async def test_a_stale_poll_cannot_revive_a_settled_input(tmp_path: Path) -> None:
    """A poll that read the form list before the answer landed applies after it."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)

    backend.settle_gate = asyncio.Event()
    answering = asyncio.create_task(
        _operations(controller, tmp_path).answer(RUN, "frm_1", {"q0": "SQLite"})
    )
    await asyncio.wait_for(backend.settle_entered.wait(), timeout=2)

    # This poll reads the form list (still pending in OpenCode), then stalls.
    backend.message_gate = asyncio.Event()
    stale = asyncio.create_task(controller._poll(run))
    for _ in range(50):
        await asyncio.sleep(0)
    backend.settle_gate.set()
    for _ in range(50):
        await asyncio.sleep(0)
    backend.message_gate.set()
    await asyncio.wait_for(stale, timeout=2)
    result = await asyncio.wait_for(answering, timeout=2)

    assert result["ok"] is True
    assert run.pending_inputs == {}
    assert run.phase == "running"
    assert len(_activity(run, "input.requested")) == 1


@pytest.mark.asyncio
async def test_message_agent_is_refused_while_a_question_is_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A new prompt would bury the question; answer or dismiss it first."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)
    server = _bind_server(monkeypatch, controller, tmp_path)

    result = json.loads(await server.message_agent(RUN, "carry on", "interrupt"))

    assert result["ok"] is False
    assert "answer_agent" in result["error"]
    assert run.phase == "needs_input"
    assert backend.settles == []
    with pytest.raises(ValueError, match="pending question"):
        await controller.switch_run_model(RUN, "provider/model")


# ---------------------------------------------------------------- waiting


@pytest.mark.asyncio
async def test_wait_agent_wakes_when_the_agent_asks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """wait_agent returns at once on needs_input, carrying the questions."""
    backend = FormBackend()
    controller, _ = _controller(tmp_path, backend)
    server = _bind_server(monkeypatch, controller, tmp_path)

    started = time.monotonic()
    waiting = asyncio.create_task(server.wait_agent(RUN, wait_s=20))
    await asyncio.sleep(0.2)
    assert not waiting.done()
    backend.forms[ROOT] = [question_form("frm_1")]
    result = json.loads(await asyncio.wait_for(waiting, timeout=5))

    assert time.monotonic() - started < 5
    assert result["status"] == "needs_input"
    assert [item["id"] for item in result["pending_inputs"]] == ["frm_1"]


# ---------------------------------------------------------------- restart


@pytest.mark.asyncio
async def test_a_restored_question_waits_for_its_details_then_clears(
    tmp_path: Path,
) -> None:
    """Only IDs survive a restart; the next readable poll settles the truth."""
    state = tmp_path / "runs.db"
    first = OpenCodeController("opencode", "provider/model", state_path=state)
    run = RunState(RUN, ROOT, tmp_path, "plan", phase="needs_input")
    run.pending_inputs = {
        "frm_1": _pending_input(question_form("frm_1"), ROOT) or {},
    }
    first._runs[RUN] = run
    first._persist(run)

    backend = FormBackend()
    backend.form_route_status = 500
    second = OpenCodeController("opencode", "provider/model", state_path=state)
    second._request = backend.request  # type: ignore[method-assign]
    second._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    restored = second._runs[RUN]
    assert restored.phase == "needs_input"
    assert second.get(RUN)["pending_inputs"] == [
        {"id": "frm_1", "session_id": ROOT, "kind": "question", "title": "Questions"}
    ]

    # Details are still unknown while the form route cannot be read.
    refused = await _operations(second, tmp_path).answer(RUN, "frm_1", {"q0": "x"})
    assert refused["ok"] is False
    assert "not known yet" in refused["error"]
    assert backend.settles == []

    # The backend restarted with the service: the form is gone.
    backend.form_route_status = None
    backend.active = set()
    backend.messages = [{"id": "m1", "type": "idle", "time": {"created": 1}}]
    await second._poll(restored)
    assert restored.pending_inputs == {}
    assert restored.phase == "completed"
    assert _activity(restored, "input.resolved") == [
        {"id": "frm_1", "outcome": "no_longer_pending"}
    ]


# ---------------------------------------------------------------- surfaces


@pytest.mark.asyncio
async def test_both_surfaces_reach_the_shared_operation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """answer_agent and POST /answer both call RunOperations.answer."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_mcp"), question_form("frm_web")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)
    server = _bind_server(monkeypatch, controller, tmp_path)

    calls: list[tuple[str, Any, bool, str | None]] = []
    shared = RunOperations.answer

    async def spy(  # noqa: PLR0913 - mirrors RunOperations.answer
        self: RunOperations,
        run_id: str,
        input_id: str,
        answers: object = None,
        *,
        dismiss: bool = False,
        message: str | None = None,
    ) -> dict[str, Any]:
        calls.append((input_id, answers, dismiss, message))
        return await shared(
            self, run_id, input_id, answers, dismiss=dismiss, message=message
        )

    monkeypatch.setattr(RunOperations, "answer", spy)

    by_mcp = json.loads(await server.answer_agent(RUN, "frm_mcp", {"q1": ["api"]}))
    async with _signed_in_client(_operations(controller, tmp_path), tmp_path) as client:
        response = await client.post(
            f"/api/runs/{RUN}/answer",
            json={"input_id": "frm_web", "dismiss": True},
            headers={"origin": ORIGIN},
        )

    assert by_mcp["ok"] is True
    assert response.status_code == 200
    assert response.json()["action"] == "dismissed"
    assert calls == [
        ("frm_mcp", {"q1": ["api"]}, False, None),
        ("frm_web", None, True, None),
    ]
    assert [(method, path) for method, path, _, _ in backend.settles] == [
        ("POST", f"/api/session/{ROOT}/form/frm_mcp/reply"),
        ("DELETE", f"/api/session/{ROOT}/form/frm_web"),
    ]
    assert run.phase == "running"


@pytest.mark.asyncio
async def test_concurrent_mcp_and_dashboard_answers_settle_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """While one surface's answer is in flight the other is refused, once."""
    backend = FormBackend()
    backend.forms[ROOT] = [question_form("frm_1")]
    controller, run = _controller(tmp_path, backend)
    await controller._poll(run)
    server = _bind_server(monkeypatch, controller, tmp_path)
    backend.settle_gate = asyncio.Event()

    by_mcp = asyncio.create_task(server.answer_agent(RUN, "frm_1", {"q0": "Postgres"}))
    await asyncio.wait_for(backend.settle_entered.wait(), timeout=2)
    async with _signed_in_client(_operations(controller, tmp_path), tmp_path) as client:
        refused = await client.post(
            f"/api/runs/{RUN}/answer",
            json={"input_id": "frm_1", "answers": {"q0": "SQLite"}},
            headers={"origin": ORIGIN},
        )
    backend.settle_gate.set()
    applied = json.loads(await asyncio.wait_for(by_mcp, timeout=2))

    assert refused.status_code == 409
    assert refused.json()["error"] == "input request is already being answered"
    assert applied["ok"] is True
    assert len(backend.settles) == 1
    assert backend.settles[0][2] == {"answer": {"q0": "Postgres"}}
    assert _activity(run, "input.resolved") == [{"id": "frm_1", "outcome": "answered"}]
