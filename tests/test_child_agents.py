# pyright: reportPrivateUsage=false
"""Child agents: their summaries, the rules that allow them, and deletion."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.child_agents import (
    ChildInfo,
    child_depths,
    child_status,
    child_summary,
    normalise_subagents,
    saved_child_info,
    subagent_rules,
)
from subcontractor.controller import OpenCodeController, RunState
from subcontractor.operations import RunOperations
from subcontractor.profile_store import ProfileStore
from subcontractor.state_store import RunStore
from tests.test_dashboard import _app, _client, _keeper, _login
from tests.test_opencode_pruning import _old_run

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------- settings


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "inherit"),
        ("inherit", "inherit"),
        (" None ", "none"),
        ("ASK", "ask"),
        ("all", "all"),
        ([], "none"),
        (["general", "explore", "explore", " "], ("explore", "general")),
        ("explore, general", ("explore", "general")),
    ],
)
def test_subagent_settings_normalise(value: object, expected: object) -> None:
    """Modes are case-insensitive; names are deduplicated and sorted."""
    assert normalise_subagents(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "*",
        "some thing",
        3,
        ["ok", 4],
        ["*"],
        ["../x"],
        ["a" * 65],
        [f"n{i}" for i in range(33)],
    ],
)
def test_unusable_subagent_settings_are_refused(value: object) -> None:
    """Wildcards, paths, oversized names and lists never become rules."""
    with pytest.raises(ValueError, match="subagent"):
        normalise_subagents(value)


def test_subagent_rules_map_each_setting() -> None:
    """Inherit sends nothing; a list denies everything but the named agents."""
    assert subagent_rules("inherit") == []
    assert subagent_rules("none") == [
        {"action": "subagent", "resource": "*", "effect": "deny"}
    ]
    assert subagent_rules("ask")[0]["effect"] == "ask"
    assert subagent_rules("all")[0]["effect"] == "allow"
    assert subagent_rules(("explore",)) == [
        {"action": "subagent", "resource": "*", "effect": "deny"},
        {"action": "subagent", "resource": "explore", "effect": "allow"},
    ]


# ---------------------------------------------------------------- summaries


def _session(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": "ses_c1",
        "parentID": "ses_root",
        "title": "Find the config loader (@explore subagent)",
        "agent": "explore",
        "model": {"providerID": "opencode-go", "id": "flash", "variant": "max"},
        "time": {"created": 1_000_000, "updated": 1_004_000},
        **fields,
    }


@pytest.mark.parametrize(
    ("time", "outcome", "status"),
    [
        ({"busy": 2000}, None, "running"),
        ({"busy": 2000, "idle": 1000}, "succeeded", "running"),
        ({"busy": 2000, "idle": 3000}, "succeeded", "completed"),
        ({"busy": 2000, "idle": 3000}, "failed", "failed"),
        ({"busy": 2000, "idle": 3000}, "interrupted", "interrupted"),
        ({}, None, "idle"),
    ],
)
def test_child_status_reads_busy_idle_and_outcome(
    time: dict[str, int], outcome: str | None, status: str
) -> None:
    """A busy time after the last idle time means the child is working."""
    session: dict[str, Any] = {"time": {"created": 1, "updated": 1, **time}}
    if outcome:
        session["outcome"] = outcome
    assert child_status(session) == status


def test_child_summary_keeps_only_what_is_shown() -> None:
    """Times become seconds and the model reads as provider/id#variant."""
    summary = child_summary(_session(title="x" * 500, cost=3, tokens={}))
    assert summary == ChildInfo(
        parent_id="ses_root",
        title="x" * 160,
        agent="explore",
        model="opencode-go/flash#max",
        status="idle",
        created_at=1000.0,
        updated_at=1004.0,
    )


def test_saved_child_info_drops_unknown_and_malformed_entries() -> None:
    """Only children the run owns come back, with unusable fields reset."""
    raw = {
        "ses_a": {
            "title": "t",
            "status": "weird",
            "created_at": True,
            "updated_at": float("nan"),
        },
        "ses_b": "not an object",
        "ses_foreign": {"title": "x"},
    }
    restored = saved_child_info(raw, {"ses_a", "ses_b"})
    assert list(restored) == ["ses_a"]
    assert restored["ses_a"]["status"] == "idle"
    assert restored["ses_a"]["created_at"] is None
    assert restored["ses_a"]["updated_at"] is None


def test_child_depths_survive_unknown_parents_and_cycles() -> None:
    """Every child gets a depth, whatever its stored parent chain says."""

    def info(parent: str | None) -> ChildInfo:
        return ChildInfo(
            parent_id=parent,
            title="",
            agent=None,
            model=None,
            status="idle",
            created_at=None,
            updated_at=None,
        )

    tree = {
        "a": info("root"),
        "b": info("a"),
        "c": info("b"),
        "lost": info("ses_gone"),
        "x": info("y"),
        "y": info("x"),
    }
    depths = child_depths("root", tree)
    assert depths["a"] == 1
    assert depths["b"] == 2
    assert depths["c"] == 3
    assert depths["lost"] == 1
    assert set(depths) == set(tree)


# ---------------------------------------------------------------- discovery


class ChildApi:
    """Native child listings with adjustable session records."""

    def __init__(self) -> None:
        """Start with one working explore child under the root."""
        self.children: dict[str, list[dict[str, Any]]] = {
            "ses_root": [_session(id="ses_c1", time={"created": 1, "busy": 5})],
        }
        self.patches: list[tuple[str, Any]] = []
        self.messages: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> httpx.Response:
        """Answer the routes discovery, settings and child reports use."""
        request = httpx.Request(method, f"http://127.0.0.1:1{path}")
        if method == "GET" and path == "/api/session":
            parent = kwargs["params"]["parentID"]
            data = self.children.get(parent, [])
            return httpx.Response(200, json={"data": data}, request=request)
        if method == "PATCH":
            self.patches.append((path, kwargs.get("body")))
            return httpx.Response(200, json={"data": {}}, request=request)
        if method == "GET" and path.endswith("/message"):
            return httpx.Response(200, json={"data": self.messages}, request=request)
        raise AssertionError((method, path))


def _run_with_children(
    tmp_path: Path,
) -> tuple[OpenCodeController, RunState, ChildApi]:
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    run = RunState("run_abc", "ses_root", tmp_path, "build")
    controller._runs[run.run_id] = run
    controller._session_to_run[run.session_id] = run.run_id
    api = ChildApi()
    controller._ensure_server = AsyncMock()  # type: ignore[method-assign]
    controller._request = api.request  # type: ignore[method-assign]
    return controller, run, api


@pytest.mark.asyncio
async def test_discovery_keeps_child_summaries_and_records_their_end(
    tmp_path: Path,
) -> None:
    """A child's agent, title and state are kept; finishing is recorded once."""
    controller, run, api = _run_with_children(tmp_path)
    assert await controller._scan_children(run)
    assert run.child_info["ses_c1"]["status"] == "running"
    assert controller.observe()["runs"][0]["child_running"] == 1

    api.children["ses_root"] = [
        _session(id="ses_c1", time={"created": 1, "busy": 5, "idle": 9}),
    ]
    api.children["ses_c1"] = [
        _session(id="ses_c2", parentID="ses_c1", agent="general"),
    ]
    assert await controller._scan_children(run)
    ended = [entry for entry in run.activity if entry["type"] == "child.ended"]
    assert [entry["data"]["session_id"] for entry in ended] == ["ses_c1"]
    assert run.child_info["ses_c1"]["status"] == "idle"

    children = controller.inspect_run(run.run_id)["children"]
    assert [(c["session_id"], c["depth"]) for c in children] == [
        ("ses_c1", 1),
        ("ses_c2", 2),
    ]
    assert children[1]["agent"] == "general"
    snapshot = controller._snapshot(run, 0)
    assert snapshot["child_status"] == {"idle": 2}


@pytest.mark.asyncio
async def test_child_summaries_and_setting_survive_a_restart(tmp_path: Path) -> None:
    """A restarted service shows the same children and subagent setting."""
    controller, run, _api = _run_with_children(tmp_path)
    await controller._scan_children(run)
    result = await controller.set_subagents(run.run_id, ["explore"])
    assert result["ok"] is True

    restored = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    again = restored._runs[run.run_id]
    assert again.subagents == ("explore",)
    assert again.child_info["ses_c1"]["agent"] == "explore"


# ---------------------------------------------------------------- settings in use


@pytest.mark.asyncio
async def test_set_subagents_patches_the_root_session(tmp_path: Path) -> None:
    """The root session's rules are replaced; a repeat changes nothing."""
    controller, run, api = _run_with_children(tmp_path)
    result = await controller.set_subagents(run.run_id, "none")
    assert result == {
        "ok": True,
        "run_id": run.run_id,
        "subagents": "none",
        "changed": True,
    }
    assert api.patches == [
        (
            "/api/session/ses_root",
            {
                "permissions": [
                    {"action": "subagent", "resource": "*", "effect": "deny"}
                ]
            },
        )
    ]
    again = await controller.set_subagents(run.run_id, "none")
    assert again["changed"] is False
    assert len(api.patches) == 1

    back = await controller.set_subagents(run.run_id, "inherit")
    assert back["changed"] is True
    assert api.patches[-1][1] == {"permissions": []}
    assert controller.observe()["runs"][0]["subagents"] == "inherit"


@pytest.mark.asyncio
async def test_a_setting_cannot_bring_back_a_run_deleted_meanwhile(
    tmp_path: Path,
) -> None:
    """A deletion that lands during the PATCH wins; nothing is written back."""
    controller, run, api = _run_with_children(tmp_path)
    store = controller._store
    assert store is not None
    controller._persist(run)
    run.phase = "completed"
    real = api.request

    async def request(method: str, path: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        if method == "PATCH":
            controller._runs.pop(run.run_id)
            store.save({"run_id": run.run_id, "phase": "completed"})
            assert store.delete_run(run.run_id)
        return await real(method, path, **kwargs)

    controller._request = request  # type: ignore[method-assign]
    result = await controller.set_subagents(run.run_id, "none")
    assert result["ok"] is False
    assert "deleted" in result["error"]
    assert store.load_all() == []


@pytest.mark.asyncio
async def test_a_refused_patch_keeps_the_old_setting(tmp_path: Path) -> None:
    """When OpenCode does not apply the rules, the run keeps its setting."""
    controller, run, _api = _run_with_children(tmp_path)

    async def refuse(method: str, path: str, **_kwargs: Any) -> httpx.Response:  # noqa: ANN401
        request = httpx.Request(method, f"http://127.0.0.1:1{path}")
        response = httpx.Response(400, request=request)
        message = "bad request"
        raise httpx.HTTPStatusError(message, request=request, response=response)

    controller._request = refuse  # type: ignore[method-assign]
    result = await controller.set_subagents(run.run_id, "none")
    assert result["ok"] is False
    assert "did not apply" in result["error"]
    assert run.subagents == "inherit"


@pytest.mark.asyncio
async def test_a_stopped_run_reports_children_seen_working_as_unknown(
    tmp_path: Path,
) -> None:
    """Counts for a stopped run never claim that a child is still working."""
    controller, run, _api = _run_with_children(tmp_path)
    await controller._scan_children(run)
    run.phase = "cancelled"
    assert controller._snapshot(run, 0)["child_status"] == {"unknown": 1}
    assert controller.observe()["runs"][0]["child_running"] == 0


@pytest.mark.asyncio
async def test_an_unusable_setting_is_refused_before_opencode(tmp_path: Path) -> None:
    """A bad value is an error result, and nothing is sent."""
    controller, run, api = _run_with_children(tmp_path)
    result = await controller.set_subagents(run.run_id, ["*"])
    assert result["ok"] is False
    assert api.patches == []
    assert run.subagents == "inherit"


@pytest.mark.asyncio
async def test_run_agent_sends_subagent_rules_with_the_new_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """run_agent's setting reaches session creation and the run's snapshot."""
    from subcontractor import server  # noqa: PLC0415

    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    bodies: list[dict[str, Any]] = []

    async def request(method: str, path: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        assert (method, path) == ("POST", "/api/session")
        bodies.append(kwargs["body"])
        return httpx.Response(
            200,
            json={"data": {"id": "ses_new"}},
            request=httpx.Request(method, f"http://127.0.0.1:1{path}"),
        )

    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(
        server, "_effective_model_for_agent", AsyncMock(return_value="provider/model")
    )
    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", request)
    monkeypatch.setattr(controller, "_post_prompt", AsyncMock(return_value={}))
    response = json.loads(
        await server.run_agent(
            "Map the repo", str(tmp_path), agent="build", wait_s=0, subagents="none"
        )
    )
    assert response["ok"] is True
    assert response["subagents"] == "none"
    assert bodies[0]["permissions"] == [
        {"action": "subagent", "resource": "*", "effect": "deny"}
    ]

    refused = json.loads(
        await server.run_agent(
            "x", str(tmp_path), agent="build", subagents="not a name!"
        )
    )
    assert refused["ok"] is False
    assert len(bodies) == 1


def test_read_only_profiles_may_start_only_explore(tmp_path: Path) -> None:
    """A read-only profile denies subagents except explore; a writable one does not."""
    store = ProfileStore(tmp_path / "agent")
    store.create("reviewer", "Review", "No edits")
    store.create("builder", "Build", "Implement", read_only=False)
    document = (tmp_path / "agent" / "mcp-reviewer.md").read_text()
    deny = '  - action: "*"\n    resource: "*"\n    effect: deny\n'
    allow = '  - action: "subagent"\n    resource: "explore"\n    effect: allow\n'
    # Last match wins, so the allowance must follow the blanket denial.
    assert 0 < document.index(deny) < document.index(allow)
    assert document.count('"subagent"') == 1
    assert "subagent" not in (tmp_path / "agent" / "mcp-builder.md").read_text()
    reviewer = store.reserve_use("mcp-reviewer")
    builder = store.reserve_use("mcp-builder")
    assert reviewer is not None
    assert reviewer.read_only is True
    assert builder is not None
    assert builder.read_only is False


async def _launch_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    read_only: bool,
    subagents: str = "inherit",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Launch a managed profile through run_agent and return what reached OpenCode."""
    from subcontractor import server  # noqa: PLC0415

    profiles = ProfileStore(tmp_path / "profiles")
    profiles.create("probe", "Probe", "Follow the request", read_only=read_only)
    controller = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    bodies: list[dict[str, Any]] = []

    async def request(method: str, path: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        assert (method, path) == ("POST", "/api/session")
        bodies.append(kwargs["body"])
        return httpx.Response(
            200,
            json={"data": {"id": "ses_new"}},
            request=httpx.Request(method, f"http://127.0.0.1:1{path}"),
        )

    monkeypatch.setattr(server, "PROFILE_STORE", profiles)
    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(
        server, "_effective_model_for_agent", AsyncMock(return_value="provider/model")
    )
    monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
    monkeypatch.setattr(controller, "_request", request)
    monkeypatch.setattr(controller, "_post_prompt", AsyncMock(return_value={}))
    response = json.loads(
        await server.run_agent(
            "Probe", str(tmp_path), agent="mcp-probe", wait_s=0, subagents=subagents
        )
    )
    return response, bodies


@pytest.mark.asyncio
async def test_read_only_profile_runs_default_to_explore_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Profiles written before the rule existed are limited at launch."""
    response, bodies = await _launch_profile(monkeypatch, tmp_path, read_only=True)
    assert response["ok"] is True
    assert response["subagents"] == ["explore"]
    assert bodies[0]["permissions"] == [
        {"action": "subagent", "resource": "*", "effect": "deny"},
        {"action": "subagent", "resource": "explore", "effect": "allow"},
    ]


@pytest.mark.asyncio
async def test_explicit_subagent_setting_overrides_the_read_only_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A caller's explicit choice is honoured for a read-only profile."""
    response, bodies = await _launch_profile(
        monkeypatch, tmp_path, read_only=True, subagents="none"
    )
    assert response["subagents"] == "none"
    assert bodies[0]["permissions"] == [
        {"action": "subagent", "resource": "*", "effect": "deny"}
    ]


@pytest.mark.asyncio
async def test_writable_profile_runs_keep_their_own_subagent_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only read-only profiles get the default limit."""
    response, bodies = await _launch_profile(monkeypatch, tmp_path, read_only=False)
    assert response["ok"] is True
    assert "subagents" not in response
    assert "permissions" not in bodies[0]


@pytest.mark.asyncio
async def test_inherit_keeps_a_legacy_read_only_profile_to_explore(
    tmp_path: Path,
) -> None:
    """Changing back to inherit does not lift the launch-time limit."""
    controller, run, api = _run_with_children(tmp_path)
    store = ProfileStore(tmp_path / "agent")
    store.create("probe", "Probe", "No edits")
    run.agent = "mcp-probe"
    run.subagents = ("explore",)
    operations = RunOperations(controller, store)
    result = await operations.set_subagents(run.run_id, "inherit")
    assert result["ok"] is True
    assert run.subagents == ("explore",)
    assert api.patches == []
    writable = await operations.set_subagents(run.run_id, "all")
    assert writable["subagents"] == "all"


# ---------------------------------------------------------------- child reports


@pytest.mark.asyncio
async def test_child_output_returns_the_newest_report(tmp_path: Path) -> None:
    """The newest assistant text and recent tool calls of one child come back."""
    controller, run, api = _run_with_children(tmp_path)
    await controller._scan_children(run)
    api.messages = [  # newest first, as requested
        {"type": "assistant", "content": [{"type": "text", "text": "Final report"}]},
        {
            "type": "assistant",
            "content": [
                {"type": "text", "text": "Looking"},
                {"type": "tool", "name": "grep", "id": "t1", "state": {"status": "ok"}},
            ],
        },
    ]
    detail = await controller.child_output(run.run_id, "ses_c1", limit_chars=6)
    assert detail["text"] == "report"
    assert detail["truncated"] is True
    assert detail["tools"] == [{"tool": "grep", "status": "ok", "call_id": "t1"}]

    with pytest.raises(ValueError, match="not a child session"):
        await controller.child_output(run.run_id, "ses_unrelated")

    async def gone(method: str, path: str, **_kwargs: Any) -> httpx.Response:  # noqa: ANN401
        request = httpx.Request(method, f"http://127.0.0.1:1{path}")
        response = httpx.Response(404, request=request)
        message = "not found"
        raise httpx.HTTPStatusError(message, request=request, response=response)

    controller._request = gone  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="no longer has"):
        await controller.child_output(run.run_id, "ses_c1")


@pytest.mark.asyncio
async def test_child_report_route_guards_ids_and_backend_errors(tmp_path: Path) -> None:
    """Only a run's own children are read; OpenCode failures are a 502."""
    controller, run, _api = _run_with_children(tmp_path)
    await controller._scan_children(run)
    operations = RunOperations(controller, ProfileStore(tmp_path / "agents"))
    keeper = _keeper(tmp_path)
    async with _client(_app(operations, keeper=keeper)) as client:
        await _login(client, keeper)
        ok = await client.get(f"/api/runs/{run.run_id}/children/ses_c1")
        other = await client.get(f"/api/runs/{run.run_id}/children/ses_other")
        malformed = await client.get(f"/api/runs/{run.run_id}/children/x%2F..")
        controller.child_output = AsyncMock(  # type: ignore[method-assign]
            side_effect=httpx.ConnectError("down")
        )
        down = await client.get(f"/api/runs/{run.run_id}/children/ses_c1")
    assert ok.status_code == 200
    assert ok.json()["session_id"] == "ses_c1"
    assert other.status_code == 404
    assert malformed.status_code == 404
    assert down.status_code == 502


# ---------------------------------------------------------------- deletion


@pytest.mark.asyncio
async def test_delete_removes_sessions_and_record_whatever_the_age(
    tmp_path: Path,
) -> None:
    """A fresh completed run goes, with its native tree, on request."""
    c, run, api, store = _old_run(tmp_path)
    c._persist(run)  # a fresh updated_at: retention would keep it
    result = await c.delete_run(run.run_id)
    assert result == {
        "ok": True,
        "run_id": run.run_id,
        "status": "deleted",
        "sessions_deleted": 2,
    }
    assert api.sessions == {"ses_unrelated": None}
    assert not store.load_all()
    assert run.run_id not in c._runs
    assert all(sid not in c._session_to_run for sid in ("ses_root", "ses_child"))


@pytest.mark.asyncio
async def test_delete_refuses_a_live_run(tmp_path: Path) -> None:
    """An active run is never deleted; it has to be cancelled first."""
    c, run, api, store = _old_run(tmp_path, phase="running")
    result = await c.delete_run(run.run_id)
    assert result["ok"] is False
    assert "cancel it" in result["error"]
    assert api.calls == []
    assert store.load_all()


@pytest.mark.asyncio
async def test_delete_keeps_the_record_when_opencode_cannot_confirm(
    tmp_path: Path,
) -> None:
    """A busy child or a failing backend leaves everything in place."""
    c, run, api, store = _old_run(tmp_path)
    api.active.add("ses_child")
    busy = await c.delete_run(run.run_id)
    assert busy["ok"] is False
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert run.pruning is False

    api.active.clear()
    api.fail_delete = True
    failed = await c.delete_run(run.run_id)
    assert failed["ok"] is False
    assert "HTTPStatusError" in failed["error"]
    assert store.load_all()
    assert run.run_id in c._runs

    api.fail_delete = False
    assert (await c.delete_run(run.run_id))["ok"] is True
    assert not store.load_all()


@pytest.mark.asyncio
async def test_delete_releases_a_held_profile_use(tmp_path: Path) -> None:
    """A deleted run cannot keep a managed profile reserved."""
    c, run, _api, _store = _old_run(tmp_path, phase="interrupted")

    class Reservation:
        released = False

        def release(self) -> None:
            self.released = True

    reservation = Reservation()
    run.profile_use = reservation  # type: ignore[assignment]
    assert (await c.delete_run(run.run_id))["ok"] is True
    await c.drain_profile_releases()
    assert reservation.released is True


@pytest.mark.asyncio
async def test_a_failing_release_does_not_fail_the_deletion(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The run is gone either way; the stuck reservation is logged."""
    c, run, _api, store = _old_run(tmp_path, phase="interrupted")

    class Reservation:
        def release(self) -> None:
            message = "flock busy"
            raise OSError(message)

    run.profile_use = Reservation()  # type: ignore[assignment]
    assert (await c.delete_run(run.run_id))["ok"] is True
    await c.drain_profile_releases()
    assert not store.load_all()
    assert "reservation remains" in caplog.text


@pytest.mark.asyncio
async def test_a_slow_opencode_deletion_says_to_repeat_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A timeout is reported as such, and the record is kept."""
    c, run, _api, store = _old_run(tmp_path)

    async def slow(_run: RunState) -> bool:
        await asyncio.sleep(5)
        return True

    monkeypatch.setattr("subcontractor.controller._PRUNE_OPENCODE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(c, "_prune_opencode_verified", slow)
    result = await c.delete_run(run.run_id)
    assert result["ok"] is False
    assert "repeat the deletion" in result["error"]
    assert store.load_all()
    assert run.pruning is False


@pytest.mark.asyncio
async def test_concurrent_deletes_delete_once(tmp_path: Path) -> None:
    """A second deletion of the same run is refused, not repeated."""
    c, run, api, store = _old_run(tmp_path)
    first, second = await asyncio.gather(
        c.delete_run(run.run_id), c.delete_run(run.run_id)
    )
    assert sorted([first["ok"], second["ok"]]) == [False, True]
    assert sum(1 for method, _ in api.calls if method == "DELETE") == 1
    assert not store.load_all()


@pytest.mark.asyncio
async def test_delete_of_an_unknown_run_is_an_error(tmp_path: Path) -> None:
    """Unknown IDs are refused without touching OpenCode."""
    c, _run, api, _store = _old_run(tmp_path)
    result = await c.delete_run("run_missing")
    assert result["ok"] is False
    assert api.calls == []


def test_store_delete_run_refuses_live_phases(tmp_path: Path) -> None:
    """The record of a running run survives even a direct store call."""
    store = RunStore(tmp_path / "runs.db")
    store.save({"run_id": "run_live", "phase": "running"})
    store.save({"run_id": "run_done", "phase": "failed"})
    assert store.delete_run("run_live") is False
    assert store.delete_run("run_done") is True
    assert [row["run_id"] for row in store.load_all()] == ["run_live"]
