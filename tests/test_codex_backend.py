"""Runs in Codex, through the controller and a stand-in for the app-server."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

import controller as controller_module
from controller import OpenCodeController, RunState

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

MODEL = "codex/gpt-test#high"
OPENCODE_MODEL = "provider/model"


class Lab:
    """Controllers that share one state file and one Codex home."""

    def __init__(self, root: Path) -> None:
        """Put a ``codex`` that runs the stand-in into ``root``."""
        self.root = root
        self.home = root / "codex-home"
        self.home.mkdir()
        self.limits(34, 48)
        self.binary = root / "codex"
        fake = Path(__file__).with_name("fake_codex.py")
        self.binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
        self.binary.chmod(0o700)
        self.controllers: list[OpenCodeController] = []

    def limits(self, primary: int, secondary: int, **more: object) -> None:
        """Set what the stand-in says of the account's limits."""
        windows = {
            "primary": {
                "usedPercent": primary,
                "windowDurationMins": 300,
                "resetsAt": 4_000_000_000,
            },
            "secondary": {
                "usedPercent": secondary,
                "windowDurationMins": 10080,
                "resetsAt": 4_100_000_000,
            },
        }
        (self.home / "limits.json").write_text(
            json.dumps({"rateLimits": windows, **more})
        )

    async def controller(self, *, codex: bool = True) -> OpenCodeController:
        """Start a controller, for which OpenCode does not exist."""
        controller = OpenCodeController(
            "opencode",
            OPENCODE_MODEL,
            state_path=self.root / "state" / "runs.db",
            allowed_models=[OPENCODE_MODEL, MODEL, "codex/gpt-test#low"],
            catalogue_settle_s=0,
            codex_binary=str(self.binary),
        )
        controller._ensure_server = AsyncMock(  # type: ignore[method-assign]
            side_effect=AssertionError("OpenCode was started")
        )
        if codex:
            assert (await controller.set_codex(True))["ok"] is True
        self.controllers.append(controller)
        return controller

    def calls(self, method: str) -> list[Any]:
        """Parameters of the calls of ``method`` that Codex received."""
        lines = (self.home / "calls.jsonl").read_text().splitlines()
        return [params for name, params in map(json.loads, lines) if name == method]

    def threads(self) -> int:
        """Count the threads that Codex has saved."""
        return sum(path.stem != "limits" for path in self.home.glob("*.json"))


@pytest_asyncio.fixture
async def lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Lab]:
    monkeypatch.setenv("FAKE_CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setattr(controller_module, "_RETRY_JITTER_S", (0.0, 0.0))
    monkeypatch.setattr(controller_module, "_RETRY_BACKOFF_S", (0.05,) * 5)
    laboratory = Lab(tmp_path)
    yield laboratory
    for controller in laboratory.controllers:
        await controller.close()


async def _start(
    controller: OpenCodeController,
    task: str,
    agent: str = "build",
    **more: Any,  # noqa: ANN401
) -> RunState:
    snapshot = await controller.start(
        task, Path("/tmp"), agent, 0, model=more.pop("model", MODEL), **more
    )
    return controller._runs[snapshot["run_id"]]


def _without_opencode_models(controller: OpenCodeController) -> None:
    """Let OpenCode answer, with an empty model list."""
    reply = httpx.Response(200, json={"data": []})
    controller._ensure_server = AsyncMock()  # type: ignore[method-assign]
    controller._request = AsyncMock(return_value=reply)  # type: ignore[method-assign]


async def _until(
    controller: OpenCodeController, run: RunState, done: Callable[[], bool]
) -> None:
    async with asyncio.timeout(15):
        while not done():
            await controller._poll(run)
            await asyncio.sleep(0.02)


async def _finished(controller: OpenCodeController, run: RunState) -> None:
    await _until(
        controller, run, lambda: run.phase not in {"running", "needs_permission"}
    )


@pytest.mark.asyncio
async def test_a_run_in_codex(lab: Lab) -> None:
    """OpenCode is not even started for it."""
    controller = await lab.controller()
    run = await _start(controller, "say hello there")
    assert run.session_id.startswith("codex_")
    await _finished(controller, run)
    assert run.phase == "completed"
    assert run.result == "hello there"
    assert [e["data"]["tool"] for e in run.activity if e["type"] == "tool"] == ["shell"]
    # Cached and reasoning tokens are counted apart, as for OpenCode.
    assert run.usage_sessions[run.session_id][1:6] == [60, 20, 10, 40, 0]
    (setup,) = lab.calls("thread/start")
    assert (setup["cwd"], setup["model"]) == ("/tmp", "gpt-test")
    assert lab.calls("turn/start")[0]["effort"] == "high"


@pytest.mark.asyncio
async def test_the_agent_decides_what_codex_may_do(lab: Lab) -> None:
    controller = await lab.controller()
    for agent in ("plan", "build"):
        await _finished(controller, await _start(controller, "say x", agent))
    plan, build = lab.calls("thread/start")
    assert (plan["sandbox"], plan["approvalPolicy"]) == ("read-only", "never")
    assert "read-only" in plan["developerInstructions"]
    assert (build["sandbox"], build["approvalPolicy"]) == (
        "workspace-write",
        "on-request",
    )


@pytest.mark.asyncio
async def test_runs_do_not_get_the_users_mcp_servers(lab: Lab) -> None:
    """No sandbox holds those, and this service may be one of them."""
    before = await lab.controller()
    run = await _start(before, "say x", "plan")
    await _finished(before, run)
    await before.close()
    controller = await lab.controller()
    await controller.message(run.run_id, "say y", "queue")
    await _finished(controller, controller._runs[run.run_id])
    for method in ("thread/start", "thread/resume"):
        (setup,) = lab.calls(method)
        assert setup["config"] == {
            "mcp_servers": {"mail": {"enabled": False}},
            "features.apps": False,
            "features.plugins": False,
        }
    assert lab.calls("config/read")[0]["cwd"] == "/tmp"


@pytest.mark.parametrize(
    ("response", "decision"),
    [("once", "accept"), ("always", "acceptForSession"), ("reject", "decline")],
)
@pytest.mark.asyncio
async def test_an_approval_is_a_permission(
    lab: Lab,
    response: Literal["once", "always", "reject"],
    decision: str,
) -> None:
    controller = await lab.controller()
    run = await _start(controller, "ask")
    await _until(controller, run, lambda: run.phase == "needs_permission")
    ((permission_id, permission),) = run.pending_permissions.items()
    assert permission["action"] == "shell"
    assert permission["command"] == "touch x"
    reply = await controller.reply_permission(run.run_id, permission_id, response)
    assert reply["ok"] is True
    await _finished(controller, run)
    assert (run.phase, run.result) == ("completed", decision)


@pytest.mark.asyncio
async def test_messages_to_a_busy_run(lab: Lab) -> None:
    """A queued one waits for the turn to end, a steering one joins it."""
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    await controller.message(run.run_id, "say second", "queue")
    await controller._poll(run)
    assert run.phase == "running"
    assert len(lab.calls("turn/start")) == 1
    await controller.message(run.run_id, "say first", "steer")
    await _finished(controller, run)
    assert len(lab.calls("turn/start")) == 2
    assert run.phase == "completed"
    assert run.result.endswith("first\n\nsecond")


@pytest.mark.asyncio
async def test_an_interrupt_starts_the_next_turn(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    await controller.message(run.run_id, "say instead", "interrupt")
    await _finished(controller, run)
    assert run.phase == "completed"
    assert run.result == "working\n\ninstead"


@pytest.mark.asyncio
async def test_cancelling(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    await controller.message(run.run_id, "say never", "queue")
    assert (await controller.cancel(run.run_id))["status"] == "cancelled"
    assert "never" not in run.result


@pytest.mark.asyncio
async def test_a_used_up_allowance_ends_the_run(lab: Lab) -> None:
    """It cannot switch to OpenCode's fallback models."""
    controller = await lab.controller()
    controller.model_policy.fallbacks = (OPENCODE_MODEL,)
    run = await _start(controller, "fail usageLimitExceeded")
    await _finished(controller, run)
    assert run.phase == "failed"
    assert "it went wrong" in str(run.error)
    assert "provider.quota" in str(run.error)
    assert len(lab.calls("turn/start")) == 1


@pytest.mark.asyncio
async def test_a_passing_error_is_retried(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "fail serverOverloaded")
    await _until(controller, run, lambda: len(lab.calls("turn/start")) > 1)
    await controller.cancel(run.run_id)


@pytest.mark.asyncio
async def test_codex_dies_and_the_run_goes_on(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "die")
    await _finished(controller, run)
    assert run.phase == "interrupted"
    await controller.message(run.run_id, "say back again", "queue")
    await _finished(controller, run)
    assert (run.phase, run.result) == ("completed", "back again")
    (resumed,) = lab.calls("thread/resume")
    assert resumed["sandbox"] == "workspace-write"


@pytest.mark.asyncio
async def test_a_run_outlives_the_service(lab: Lab) -> None:
    """Its past is read back from Codex, and not reported twice."""
    before = await lab.controller()
    run = await _start(before, "say one", "plan")
    await _finished(before, run)
    await before.close()

    controller = await lab.controller()
    restored = controller._runs[run.run_id]
    await controller.message(run.run_id, "say two", "queue")
    await _finished(controller, restored)
    assert restored.result == "one\n\ntwo"
    (resumed,) = lab.calls("thread/resume")
    assert (resumed["sandbox"], resumed["model"]) == ("read-only", "gpt-test")


@pytest.mark.asyncio
async def test_subagents_of_codex(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "delegate")
    await _finished(controller, run)
    assert run.phase == "completed"
    (child,) = run.child_info.values()
    assert child["status"] == "completed"
    assert run.result == "delegated"

    await _finished(controller, await _start(controller, "say x", subagents="none"))
    alone = lab.calls("thread/start")[-1]
    assert alone["config"]["agents.enabled"] is False


@pytest.mark.asyncio
async def test_deleting_a_run_deletes_its_threads(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "delegate")
    await _finished(controller, run)
    assert lab.threads() == 2
    result = await controller.delete_run(run.run_id)
    assert (result["ok"], result["sessions_deleted"]) == (True, 2)
    assert lab.threads() == 0


@pytest.mark.asyncio
async def test_retention_needs_codex_to_be_on(lab: Lab) -> None:
    """While it is off, its runs can be read but not looked after."""
    controller = await lab.controller()
    run = await _start(controller, "say x")
    await _finished(controller, run)
    await controller.close()
    with sqlite3.connect(lab.root / "state" / "runs.db") as db:
        db.execute("UPDATE runs SET updated_at = '2020-01-01 00:00:00'")
        (saved,) = db.execute("SELECT payload FROM runs").fetchone()
    # Versions that do not know Codex skip records of a newer schema.
    assert json.loads(saved)["schema_version"] == 2

    controller = await lab.controller(codex=False)
    controller.codex_enabled = False
    assert await controller.prune_expired_runs() == 0
    assert "Codex, which is off" in controller.get(run.run_id)["session_note"]
    assert (await controller.delete_run(run.run_id))["ok"] is False
    controller.codex_enabled = True
    assert await controller.prune_expired_runs() == 1
    assert lab.threads() == 0


@pytest.mark.asyncio
async def test_what_codex_runs_cannot_be_given(lab: Lab) -> None:
    controller = await lab.controller(codex=False)
    with pytest.raises(ValueError, match="Codex is off"):
        await _start(controller, "say x")
    await controller.set_codex(True)
    with pytest.raises(ValueError, match="plan or build"):
        await _start(controller, "say x", "mcp-research")
    with pytest.raises(ValueError, match="subagents must be"):
        await _start(controller, "say x", subagents=["explore"])
    with pytest.raises(ValueError, match="cannot fall back"):
        await _start(controller, "say x", fallback_models=(OPENCODE_MODEL,))
    run = await _start(controller, "say x")
    await _finished(controller, run)
    with pytest.raises(ValueError, match="cannot move"):
        await controller.switch_run_model(run.run_id, OPENCODE_MODEL)
    assert (await controller.set_subagents(run.run_id, "none"))["ok"] is False
    await controller.switch_run_model(run.run_id, "codex/gpt-test#low")
    await controller.message(run.run_id, "say y", "queue")
    await _finished(controller, run)
    assert lab.calls("turn/start")[-1]["effort"] == "low"


@pytest.mark.asyncio
async def test_agents_cannot_read_the_services_settings(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_SUBAGENTS_STATE_PATH", "/private")
    await lab.controller()
    (names,) = lab.calls("environment")
    assert "FAKE_CODEX_HOME" in names
    assert "OPENCODE_SUBAGENTS_STATE_PATH" not in names


@pytest.mark.asyncio
async def test_turning_codex_on_and_off(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "wait")
    assert "still active" in (await controller.set_codex(False))["error"]
    await controller.cancel(run.run_id)
    assert (await controller.set_codex(False))["codex"] is False
    controller._codex.client.binary = str(lab.root / "missing")
    assert "not found" in (await controller.set_codex(True))["error"]
    assert (await lab.controller(codex=False)).codex_enabled is False


@pytest.mark.asyncio
async def test_codexs_models_join_the_list(lab: Lab) -> None:
    """Unless Codex is off."""
    controller = await lab.controller()
    _without_opencode_models(controller)
    models = {item["model"]: item for item in await controller.available_models()}
    assert models["codex/gpt-test"]["enabled"] is True
    assert (await controller.model_catalogue())["codex/gpt-test"] == {"low", "high"}
    await controller.set_codex(False)
    assert await controller.available_models() == []


@pytest.mark.asyncio
async def test_an_effort_must_be_one_codex_offers(lab: Lab) -> None:
    controller = await lab.controller()
    _without_opencode_models(controller)
    controller.model_policy.allowed = (OPENCODE_MODEL, "codex/gpt-test")
    assert await controller.select_model("codex/gpt-test#low") == "codex/gpt-test#low"
    with pytest.raises(ValueError, match="not advertised"):
        await controller.select_model("codex/gpt-test#huge")


@pytest.mark.asyncio
async def test_codexs_quota(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    import server  # noqa: PLC0415

    controller = await lab.controller()
    controller.model_policy.fallbacks = (OPENCODE_MODEL,)
    _without_opencode_models(controller)
    monkeypatch.setattr(server, "controller", controller)
    reply = json.loads(await server.check_quota(MODEL))
    assert (reply["status"], reply["quota_of"]) == ("available", "codex")
    assert reply["quota"]["5 hours"]["used_percent"] == 34
    assert reply["quota"]["weekly"]["used_percent"] == 48

    lab.limits(100, 48)
    reply = json.loads(await server.check_quota(MODEL))
    assert reply["status"] == "used_up"
    assert reply["alternatives"] == [OPENCODE_MODEL]
    assert "cannot switch" in reply["note"]
    # Reached, although no window is quite full.
    lab.limits(12, 99, ordinaryUsageAllowed=False)
    reply = json.loads(await server.check_quota(MODEL))
    assert reply["quota"]["weekly"]["limited"] is True

    await controller.set_codex(False)
    assert json.loads(await server.check_quota(MODEL))["ok"] is False
    controller._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx.ConnectError("no OpenCode")
    )
    controller._catalogue = None
    reply = json.loads(await server.check_quota(MODEL))
    assert (reply["status"], reply["quota_unavailable"]) == ("unknown", "Codex is off")
