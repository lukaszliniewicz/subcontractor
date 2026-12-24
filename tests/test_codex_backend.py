"""Runs in Codex, through the controller and a stand-in for the app-server."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
import signal
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from subcontractor import codex_backend, codex_client
from subcontractor import controller as controller_module
from subcontractor.controller import OpenCodeController, RunState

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

    def _log(self) -> list[tuple[str, Any]]:
        path = self.home / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [(name, params) for name, params in map(json.loads, lines)]

    def methods(self) -> set[str]:
        """Name the methods called so far."""
        return {name for name, _ in self._log()}

    def calls(self, method: str) -> list[Any]:
        """Parameters of the calls of ``method`` that Codex received."""
        return [params for name, params in self._log() if name == method]

    def make(self, name: str, *methods: str) -> None:
        """Let Codex ``hang`` at, or ``refuse``, these methods from now on."""
        (self.home / name).write_text(" ".join(methods))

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


async def _kill(controller: OpenCodeController) -> None:
    """End Codex, and wait until that is known."""
    process = controller._codex.client._process
    assert process is not None
    process.kill()
    reader = controller._codex.client._reader
    assert reader is not None
    await asyncio.wait({reader}, timeout=5)


async def _soon(done: Callable[[], bool]) -> None:
    """Wait for something that nobody announces."""
    for _ in range(500):
        if done():
            return
        await asyncio.sleep(0.02)
    pytest.fail("it did not happen")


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
    assert permission["networkApprovalContext"] == {"host": "example.org"}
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
async def test_a_waiting_prompt_fails_with_codex(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    await controller.message(run.run_id, "say never", "queue")
    await _kill(controller)
    await _finished(controller, run)
    assert run.phase == "failed"
    assert "prompt was not started" in str(run.error)


@pytest.mark.asyncio
async def test_a_waiting_prompt_is_lost_with_the_service(lab: Lab) -> None:
    """The run says that it was interrupted instead of waiting for ever."""
    before = await lab.controller()
    run = await _start(before, "wait")
    await _until(before, run, lambda: run.result == "working")
    await before.message(run.run_id, "say never", "queue")
    await before.close()
    controller = await lab.controller()
    snapshot = await controller.wait(run.run_id, wait_seconds=1, until="attention")
    assert snapshot["status"] == "interrupted"


@pytest.mark.asyncio
async def test_an_answered_run_ends_with_the_service(lab: Lab) -> None:
    before = await lab.controller()
    run = await _start(before, "ask")
    await _until(before, run, lambda: run.phase == "needs_permission")
    # The stand-in is to answer, but not to end the turn.
    process = before._codex.client._process
    assert process is not None
    process.send_signal(signal.SIGSTOP)
    await before.reply_permission(
        run.run_id, next(iter(run.pending_permissions)), "once"
    )
    process.send_signal(signal.SIGCONT)
    process.kill()
    await before.close()
    controller = await lab.controller()
    snapshot = await controller.wait(run.run_id, wait_seconds=1, until="attention")
    assert snapshot["status"] == "interrupted"


@pytest.mark.parametrize("method", ["turn/start", "thread/resume"])
@pytest.mark.asyncio
async def test_a_refused_message_changes_nothing(lab: Lab, method: str) -> None:
    before = await lab.controller()
    run = await _start(before, "say x")
    await _finished(before, run)
    await before.close()
    controller = await lab.controller()
    run = controller._runs[run.run_id]
    lab.make("refuse", method)
    with pytest.raises(httpx.HTTPStatusError, match="refused for the test"):
        await controller.message(run.run_id, "say y", "queue")
    await controller._poll(run)
    assert (run.phase, run.result) == ("completed", "x")
    lab.make("refuse")
    await controller.message(run.run_id, "say y", "queue")
    await _finished(controller, run)
    assert run.result == "x\n\ny"


def _hurry(monkeypatch: pytest.MonkeyPatch, controller: OpenCodeController) -> None:
    """Give up on ``turn/start`` soon."""
    monkeypatch.setattr(codex_client, "_QUESTION_TIMEOUT_S", 0.5)
    call = controller._codex.client._call

    async def hurried(method: str, params: Any, limit_s: float) -> Any:  # noqa: ANN401
        return await call(method, params, 0.5 if method == "turn/start" else limit_s)

    monkeypatch.setattr(controller._codex.client, "_call", hurried)


@pytest.mark.asyncio
async def test_a_hanging_codex_is_replaced(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt it did not answer cannot take effect later."""
    controller = await lab.controller()
    run = await _start(controller, "say x")
    await _finished(controller, run)
    lab.make("hang", "turn/start", "config/read")
    _hurry(monkeypatch, controller)
    await controller.message(run.run_id, "say y", "queue")
    await _finished(controller, run)
    assert run.phase == "failed"
    assert "did not answer turn/start" in str(run.error)
    lab.make("hang")
    await controller.message(run.run_id, "say z", "queue")
    await _finished(controller, run)
    assert (run.phase, run.result) == ("completed", "x\n\nz")


@pytest.mark.asyncio
async def test_a_slow_answer_costs_no_other_run_its_turn(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt has failed, so its turn is stopped if it begins after all."""
    controller = await lab.controller()
    other = await _start(controller, "wait")
    run = await _start(controller, "say x")
    await _finished(controller, run)
    lab.make("hang", "turn/start")
    _hurry(monkeypatch, controller)
    await controller.message(run.run_id, "wait", "queue")
    await _finished(controller, run)
    assert run.phase == "failed"
    lab.make("hang")
    # Any request lets the stand-in go on.
    await controller._codex.rate_limits()
    await _soon(lambda: "turn/interrupt" in lab.methods())
    await _soon(lambda: run.session_id not in controller._codex.active())
    interrupted = lab.calls("turn/interrupt")
    assert [f"codex_{call['threadId']}" for call in interrupted] == [run.session_id]
    await controller._poll(other)
    assert (other.phase, other.result) == ("running", "working")


@pytest.mark.asyncio
async def test_a_start_that_is_given_up_leaves_no_half_ready_codex(lab: Lab) -> None:
    lab.make("hang", "initialize")
    controller = await lab.controller(codex=False)
    enabling = asyncio.create_task(controller.set_codex(True))
    await _soon(lambda: "initialize" in lab.methods())
    enabling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await enabling
    assert not controller._codex.client.running
    lab.make("hang")
    assert (await controller.set_codex(True))["ok"] is True


@pytest.mark.asyncio
async def test_a_cancelled_run_starts_no_waiting_prompt(lab: Lab) -> None:
    """Even if the turn before it ends before the interrupt is answered."""
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    await controller.message(run.run_id, "say never", "queue")
    lab.make("early", "turn/interrupt")
    assert (await controller.cancel(run.run_id))["status"] == "cancelled"
    assert len(lab.calls("turn/start")) == 1


@pytest.mark.asyncio
async def test_a_refused_message_does_not_undo_a_cancellation(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await lab.controller()
    run = await _start(controller, "wait")

    async def refuse(*_: Any) -> Any:  # noqa: ANN401
        # The cancellation did not wait for this message any longer.
        run.cancel_requested, run.phase = True, "cancel_unconfirmed"
        message = "refused"
        raise httpx.HTTPStatusError(
            message,
            request=httpx.Request("POST", "http://codex"),
            response=httpx.Response(400),
        )

    monkeypatch.setattr(controller, "_post_prompt", refuse)
    with pytest.raises(httpx.HTTPStatusError):
        await controller.message(run.run_id, "say x", "queue")
    assert run.phase in {"cancel_unconfirmed", "cancelled"}


@pytest.mark.asyncio
async def test_one_refused_prompt_does_not_hold_up_the_next(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    for task in ("say one", "say two"):
        await controller.message(run.run_id, task, "queue")
    lab.make("refuse", "turn/start")
    await controller.message(run.run_id, "say zero", "steer")
    await _until(controller, run, lambda: len(lab.calls("turn/start")) == 3)
    await _finished(controller, run)
    assert run.phase == "failed"
    assert controller._codex.active() == {}


@pytest.mark.asyncio
async def test_text_cut_off_by_a_restart_is_not_repeated(lab: Lab) -> None:
    before = await lab.controller()
    run = await _start(before, "work")
    await _until(before, run, lambda: run.result.endswith("streaming"))
    await before.close()
    controller = await lab.controller()
    run = controller._runs[run.run_id]
    await _finished(controller, run)
    assert run.result == "saved\n\nstreaming"


@pytest.mark.asyncio
async def test_what_happens_within_a_turn(lab: Lab) -> None:
    """A command may begin and end between two looks at the run."""
    controller = await lab.controller()
    run = await _start(controller, "wait")
    await _until(controller, run, lambda: run.result == "working")
    for command in ("run a", "run b"):
        await controller.message(run.run_id, command, "steer")
        await _until(controller, run, lambda: not run.inflight_controls)
    await controller.message(run.run_id, "say done", "steer")
    await _finished(controller, run)
    assert sum(event["type"] == "tool" for event in run.activity) == 3
    # The final reply is told from the narration before it in the same message.
    assert run.reply_offset is not None
    assert run.result.startswith("working")
    assert run.result[run.reply_offset :] == "done"
    # More calls than are remembered: none is reported a second time.
    run = await _start(controller, "busy 250")
    await _finished(controller, run)
    for _ in range(2):
        await controller.message(run.run_id, "busy 250", "queue")
        await _finished(controller, run)
    reported = run.activity_base + len(run.activity)
    for _ in range(3):
        await controller._poll(run)
    assert run.activity_base + len(run.activity) == reported
    run = await _start(controller, "compact")
    await _finished(controller, run)
    assert (run.compactions, run.compaction_loop) == (3, False)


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


@pytest.mark.parametrize("restarted", [True, False])
@pytest.mark.asyncio
async def test_a_thread_that_is_only_named_is_no_subagent(
    lab: Lab, *, restarted: bool
) -> None:
    """Neither is it deleted with the run, nor does it lose its own settings."""
    controller = await lab.controller()
    other = await _start(controller, "say x", "plan")
    await _finished(controller, other)
    run = await _start(controller, f"meddle {other.session_id.removeprefix('codex_')}")
    await _finished(controller, run)
    if restarted:
        await controller.close()
        controller = await lab.controller()
        run, other = (controller._runs[item.run_id] for item in (run, other))
    result = await controller.delete_run(run.run_id)
    assert (result["ok"], result["sessions_deleted"]) == (True, 1)
    await _kill(controller)
    await controller.message(other.run_id, "say y", "queue")
    await _finished(controller, other)
    assert other.result == "x\n\ny"
    assert lab.calls("thread/resume")[-1]["sandbox"] == "read-only"


@pytest.mark.asyncio
async def test_a_thread_codex_loses_for_a_while_keeps_its_rights(lab: Lab) -> None:
    before = await lab.controller()
    run = await _start(before, "say x", "plan")
    await _finished(before, run)
    await before.close()
    controller = await lab.controller()
    run = controller._runs[run.run_id]
    lab.make("refuse", "thread/read")
    saved = lab.home / f"{run.session_id.removeprefix('codex_')}.json"
    hidden = saved.rename(saved.with_suffix(".hidden"))
    lab.make("refuse")
    await controller._poll(run)
    hidden.rename(saved)
    await controller.message(run.run_id, "say y", "queue")
    await _finished(controller, run)
    assert lab.calls("thread/resume")[-1]["sandbox"] == "read-only"


@pytest.mark.asyncio
async def test_more_subagents_than_one_page_of_opencodes(lab: Lab) -> None:
    controller = await lab.controller()
    run = await _start(controller, "crowd 60")
    await _finished(controller, run)
    assert (run.phase, len(run.child_info)) == ("completed", 60)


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
    # Codex would go on with the last effort, instead of the model's usual one.
    controller.model_policy.allowed = (OPENCODE_MODEL, MODEL, "codex/gpt-test")
    await controller.switch_run_model(run.run_id, MODEL)
    await controller.switch_run_model(run.run_id, "codex/gpt-test")
    await controller.message(run.run_id, "say z", "queue")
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
    finished = await _start(controller, "say x")
    await _finished(controller, finished)
    run = await _start(controller, "wait")
    assert "still active" in (await controller.set_codex(False))["error"]
    await controller.cancel(run.run_id)
    assert controller._codex.client.running
    save = controller._save_service_settings

    async def slowly(**settings: Any) -> None:  # noqa: ANN401
        # Whoever comes now is told, instead of being cut off a moment later.
        with pytest.raises(ValueError, match="Codex, which is off"):
            await controller.message(finished.run_id, "say y", "queue")
        await save(**settings)

    controller._save_service_settings = slowly  # type: ignore[method-assign]
    result = await controller.set_codex(False)
    assert (result["ok"], result.get("error")) == (True, None)
    assert (finished.phase, finished.result) == ("completed", "x")
    controller._save_service_settings = save  # type: ignore[method-assign]
    # Nor does a look at an old run start it again.
    await controller.wait(run.run_id, wait_seconds=0)
    await controller._poll(run)
    assert not controller._codex.client.running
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
async def test_a_hanging_codex_does_not_hide_opencodes_models(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_backend, "_LISTING_WAIT_S", 0.3)
    lab.make("hang", "model/list")
    controller = await lab.controller()
    _without_opencode_models(controller)
    async with asyncio.timeout(3):
        for _ in range(3):
            controller._catalogue = None
            assert await controller.available_models() == []
    # It was waited for once, and its answer is not needed again.
    assert len(lab.calls("model/list")) == 1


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
    from subcontractor import server  # noqa: PLC0415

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
    assert reply["alternatives"] == []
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
