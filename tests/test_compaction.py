# pyright: reportPrivateUsage=false
"""Which model writes compaction summaries, and how compactions are counted."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from subcontractor import controller as controller_module
from subcontractor.controller import (
    COMPACTION_OPENCODE,
    COMPACTION_SESSION,
    OpenCodeController,
    RunState,
    _backend_environment,
)
from tests.test_review_regressions import FakeResponse, default_response

if TYPE_CHECKING:
    from pathlib import Path

SENTINEL = controller_module._SESSION_MODEL_SENTINEL


def _controller(tmp_path: Path) -> OpenCodeController:
    return OpenCodeController(
        "opencode",
        "opencode-go/deepseek-v4.1-flash#max",
        state_path=tmp_path / "state" / "runs.db",
        allowed_models=["opencode-go/deepseek-v4.1-flash#max", "vendor/big-window"],
    )


def test_runs_compact_with_their_own_model_by_default(tmp_path: Path) -> None:
    """The service's OpenCode gets the sentinel unless told otherwise."""
    controller = _controller(tmp_path)
    assert controller.compaction_model == COMPACTION_SESSION
    assert controller._backend_config(controller._backend_compaction()[0]) == {
        "agents": {"compaction": {"model": SENTINEL}}
    }
    assert controller._backend_config(COMPACTION_OPENCODE) is None
    assert controller._backend_config("vendor/big-window") == {
        "agents": {"compaction": {"model": "vendor/big-window"}}
    }


def test_backend_config_merges_with_the_operators_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing OPENCODE_CONFIG_CONTENT is kept and extended, not replaced."""
    monkeypatch.setenv(
        "OPENCODE_CONFIG_CONTENT",
        json.dumps({"agents": {"compaction": {"prompt": "short"}}, "theme": "x"}),
    )
    environment, applied = _backend_environment(
        {"agents": {"compaction": {"model": "a/b"}}}
    )
    assert applied is True
    merged = json.loads(environment["OPENCODE_CONFIG_CONTENT"])
    assert merged == {
        "agents": {"compaction": {"prompt": "short", "model": "a/b"}},
        "theme": "x",
    }
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "{not json")
    untouched, applied = _backend_environment({"agents": {}})
    assert applied is False
    assert untouched["OPENCODE_CONFIG_CONTENT"] == "{not json"
    same = json.dumps({"agents": {"compaction": {"model": "a/b"}}})
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", same)
    _, applied = _backend_environment({"agents": {"compaction": {"model": "a/b"}}})
    assert applied is True  # already in place counts as applied
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT")
    assert "OPENCODE_CONFIG_CONTENT" not in _backend_environment(None)[0]


@pytest.mark.asyncio
async def test_the_backend_is_started_with_the_compaction_override(
    tmp_path: Path,
) -> None:
    """The OpenCode server receives the override in its environment."""
    binary = tmp_path / "fake-opencode"
    binary.write_text('#!/bin/sh\nenv -0 > "$0.env"\nexit 3\n', encoding="utf-8")
    binary.chmod(0o700)
    controller = OpenCodeController(
        str(binary), "provider/model", startup_timeout_s=5.0
    )
    with pytest.raises(RuntimeError, match="exited with code 3"):
        await controller._ensure_server()
    dumped = (tmp_path / "fake-opencode.env").read_text(encoding="utf-8")
    child_env = dict(
        entry.split("=", 1) for entry in dumped.split("\0") if "=" in entry
    )
    content = json.loads(child_env["OPENCODE_CONFIG_CONTENT"])
    assert content["agents"]["compaction"]["model"] == SENTINEL


@pytest.mark.asyncio
async def test_the_compaction_setting_is_validated_and_saved(tmp_path: Path) -> None:
    """Modes and allowed models are accepted, saved and restored."""
    controller = _controller(tmp_path)
    controller._try_catalogue = AsyncMock(return_value=None)  # type: ignore[method-assign]
    chosen = await controller.set_compaction_model("vendor/big-window")
    assert chosen["ok"] is True
    assert chosen["compaction_model"] == "vendor/big-window"
    refused = await controller.set_compaction_model("vendor/not-allowed")
    assert refused["ok"] is False
    assert controller.compaction_model == "vendor/big-window"
    assert _controller(tmp_path).compaction_model == "vendor/big-window"
    await controller.set_run_limit(9)
    restarted = _controller(tmp_path)
    assert restarted.compaction_model == "vendor/big-window"
    assert restarted.max_concurrent_runs == 9
    back = await restarted.set_compaction_model(" session ")
    assert back["compaction_model"] == COMPACTION_SESSION


def _compaction_responses(status: str, model: dict[str, str]) -> Any:  # noqa: ANN401
    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url.endswith("/message"):
            messages: list[dict[str, Any]] = [
                {
                    "id": "msg_0002",
                    "type": "compaction",
                    "status": status,
                    "reason": "auto",
                    "model": model,
                    "time": {"created": int(time.time() * 1000)},
                },
                {"id": "msg_0001", "type": "user", "content": []},
            ]
            return FakeResponse({"data": messages, "cursor": {"next": None}})
        if url.endswith(("/permission", "/form", "/inbox", "/job", "/active")):
            return default_response(url)
        return FakeResponse({"data": {}})

    return request


@pytest.mark.asyncio
async def test_a_compaction_is_counted_once_and_survives_a_restart(
    tmp_path: Path,
) -> None:
    """Seen running, then finished, then again after a restart: one count."""
    controller = _controller(tmp_path)
    controller._backend_compaction_model = COMPACTION_SESSION
    run = RunState("run_c", "ses_c", tmp_path, "build")
    run.model = "opencode-go/deepseek-v4.1-flash#max"
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    own = {"providerID": "opencode-go", "id": "deepseek-v4.1-flash", "variant": "max"}
    controller._request = _compaction_responses("running", own)  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.compactions == 0
    controller._request = _compaction_responses("completed", own)  # type: ignore[method-assign]
    await controller._poll(run)
    await controller._poll(run)
    assert run.compactions == 1
    assert controller.compaction_mismatch is None
    assert any(item["type"] == "compaction" for item in run.activity)
    controller._persist(run)

    restarted = _controller(tmp_path)
    restored = restarted._runs[run.run_id]
    assert restored.compactions == 1
    restarted._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    restarted._request = _compaction_responses("completed", own)  # type: ignore[method-assign]
    await restarted._poll(restored)
    assert restored.compactions == 1


@pytest.mark.asyncio
async def test_a_summary_by_another_model_is_reported(tmp_path: Path) -> None:
    """If OpenCode ignores the override, doctor and configure_service say so."""
    controller = _controller(tmp_path)
    controller._backend_compaction_model = COMPACTION_SESSION
    run = RunState("run_m", "ses_m", tmp_path, "build")
    run.model = "opencode-go/deepseek-v4.1-flash#max"
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    terra = {"providerID": "openai", "id": "gpt-6.1-terra", "variant": "xhigh"}
    controller._request = _compaction_responses("completed", terra)  # type: ignore[method-assign]
    await controller._poll(run)
    warning = controller.service_settings()["compaction_warning"]
    assert "openai/gpt-6.1-terra#xhigh" in warning


@pytest.mark.parametrize(
    ("reply", "flag"),
    [
        ("", "empty_reply"),
        ("   \n", "empty_reply"),
        ("All three bugs are fixed; tests pass.", None),
        (
            "## What I did\n- read files\n\n## What is left\n- the report\n",
            "handoff_reply",
        ),
        ("**What I did:**\n- a\n**What remains:**\n- b", "handoff_reply"),
        (
            "## Objective\n- x\n## Work State\n### Completed\n- y\n## Next Move\n1. z",
            "handoff_reply",
        ),
        ("## Findings\n- one\n## Next steps\n- fix it", None),
    ],
)
def test_finished_replies_are_classified(reply: str, flag: str | None) -> None:
    """Empty and hand-over replies are flagged; ordinary reports are not."""
    assert controller_module._reply_flag(reply, compacted=True) == flag


def test_hand_over_headings_without_a_compaction_are_a_normal_report() -> None:
    """A report titled 'What I did / What remains' is fine on an uncompacted run."""
    report = "## What I did\n- fixed it\n## What remains\n- nothing urgent"
    assert controller_module._reply_flag(report, compacted=False) is None
    assert controller_module._reply_flag("", compacted=False) == "empty_reply"


@pytest.mark.asyncio
async def test_compactions_from_before_the_upgrade_are_not_judged(
    tmp_path: Path,
) -> None:
    """A run saved without compaction tracking only records its old compactions."""
    controller = _controller(tmp_path)
    controller._backend_compaction_model = COMPACTION_SESSION
    run = RunState("run_o", "ses_o", tmp_path, "build")
    run.model = "opencode-go/deepseek-v4.1-flash#max"
    run.compaction_baseline = True
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    terra = {"providerID": "openai", "id": "gpt-6.1-terra", "variant": "xhigh"}
    controller._request = _compaction_responses("completed", terra)  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.compactions == 1
    assert run.compaction_baseline is False
    assert "compaction_warning" not in controller.service_settings()
    assert not [item for item in run.activity if item["type"] == "compaction"]


@pytest.mark.asyncio
async def test_a_compaction_before_the_backend_started_raises_no_warning(
    tmp_path: Path,
) -> None:
    """Only compactions written by the current backend can show a mismatch."""
    controller = _controller(tmp_path)
    controller._backend_compaction_model = COMPACTION_SESSION
    controller._backend_started_at = time.time() + 60
    run = RunState("run_p", "ses_p", tmp_path, "build")
    run.model = "opencode-go/deepseek-v4.1-flash#max"
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    terra = {"providerID": "openai", "id": "gpt-6.1-terra", "variant": "xhigh"}
    controller._request = _compaction_responses("completed", terra)  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.compactions == 1
    assert "compaction_warning" not in controller.service_settings()


def test_the_final_reply_is_the_text_after_the_last_user_message() -> None:
    """Only a finished turn has a final reply."""
    messages: list[dict[str, Any]] = [
        {"type": "user", "content": []},
        {"type": "assistant", "content": [{"type": "text", "text": "old"}]},
        {"type": "user", "content": []},
        {"type": "assistant", "content": [{"type": "tool-call"}]},
        {"type": "assistant", "content": [{"type": "text", "text": "new"}]},
    ]
    assert controller_module._final_reply(messages) is None
    messages.append({"type": "idle", "outcome": "succeeded"})
    assert controller_module._final_reply(messages) == "new"


@pytest.mark.asyncio
async def test_an_empty_final_reply_is_flagged_on_completion(tmp_path: Path) -> None:
    """A run that ends a turn with no text completes, flagged."""
    controller = _controller(tmp_path)
    run = RunState("run_e", "ses_e", tmp_path, "build")
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        del method, kwargs
        if url.endswith("/message"):
            messages: list[dict[str, Any]] = [
                {"id": "msg_3", "type": "idle", "outcome": "succeeded"},
                {"id": "msg_2", "type": "assistant", "content": []},
                {"id": "msg_1", "type": "user", "content": []},
            ]
            return FakeResponse({"data": messages, "cursor": {"next": None}})
        return default_response(url)

    controller._request = request  # type: ignore[method-assign]
    await controller._poll(run)
    snapshot = controller.get(run.run_id)
    assert snapshot["status"] == "completed"
    assert [flag["code"] for flag in snapshot["flags"]] == ["empty_reply"]
    assert controller.observe()["runs"][0]["flags"] == ["empty_reply"]


def test_three_quick_compactions_are_a_loop(tmp_path: Path) -> None:
    """Compactions far apart are normal; three close together are a loop."""
    controller = _controller(tmp_path)
    run = RunState("run_l", "ses_l", tmp_path, "build")
    done = {"status": "completed", "model": None}
    for steps in (10, 200, 400):
        run.assistant_steps = steps
        controller._observe_compaction(run, done)
    assert run.compaction_loop is False
    for steps in (420, 440):
        run.assistant_steps = steps
        controller._observe_compaction(run, done)
    assert run.compaction_loop is True
    assert run.compactions == 5
    assert "compaction_loop" in controller_module._run_flags(run)


def test_a_saved_compaction_model_the_policy_no_longer_allows_is_not_used(
    tmp_path: Path,
) -> None:
    """The policy is checked when the backend starts, not only when saved."""
    controller = _controller(tmp_path)
    controller.compaction_model = "vendor/withdrawn"
    setting, note = controller._backend_compaction()
    assert setting == COMPACTION_SESSION
    assert note is not None
    assert "vendor/withdrawn" in note
    controller.compaction_model = controller.model_policy.default
    assert controller._backend_compaction() == (controller.model_policy.default, None)


@pytest.mark.asyncio
async def test_a_restart_does_not_recount_compactions_whose_ids_were_dropped(
    tmp_path: Path,
) -> None:
    """Compactions older than the newest one counted are not counted again."""
    controller = _controller(tmp_path)
    run = RunState("run_r", "ses_r", tmp_path, "build")
    run.compactions = 70
    run.compaction_counted_until = time.time() * 1000 + 60_000
    controller._runs[run.run_id] = run
    controller._refresh_children = AsyncMock(return_value=True)  # type: ignore[method-assign]
    model = {"providerID": "opencode-go", "id": "deepseek-v4.1-flash"}
    controller._request = _compaction_responses("completed", model)  # type: ignore[method-assign]
    await controller._poll(run)
    assert run.compactions == 70
    assert run.compaction_loop is False


def test_narration_before_an_empty_last_message_is_not_the_reply() -> None:
    """Only the last assistant message is the reply, even when it is empty."""
    messages: list[dict[str, Any]] = [
        {"type": "user", "content": []},
        {"type": "assistant", "content": [{"type": "text", "text": "I will look"}]},
        {"type": "assistant", "content": []},
        {"type": "idle", "outcome": "succeeded"},
    ]
    reply = controller_module._final_reply(messages)
    assert reply == ""
    assert controller_module._reply_flag(reply, compacted=False) == "empty_reply"


def test_heading_detection_stays_fast_on_hostile_lines() -> None:
    """Long runs of spaces cannot make the classifier backtrack."""
    hostile = "## What I did" + " " * 5000 + "!\n" + "a" + " " * 5000 + "b"
    started = time.perf_counter()
    controller_module._reply_flag(hostile, compacted=True)
    assert time.perf_counter() - started < 0.5
    assert controller_module._heading_text("**What I did:**") == "what i did"
    assert controller_module._heading_text("__Next   move__") == "next move"
    assert controller_module._heading_text("Done, all tests pass.") is None


@pytest.mark.parametrize("damaged", ["{broken", "[]"])
@pytest.mark.asyncio
async def test_a_save_repairs_an_unreadable_settings_record(
    tmp_path: Path, damaged: str
) -> None:
    """A damaged service record is replaced, as startup already ignores it."""
    controller = _controller(tmp_path)
    assert controller._store is not None
    with sqlite3.connect(controller._store.path) as db:
        db.execute(
            "INSERT OR REPLACE INTO settings (key, payload) VALUES (?, ?)",
            ("service", damaged),
        )
    assert (await controller.set_stall_minutes(7))["ok"] is True
    assert controller._store.get_setting("service") == {"stall_minutes": 7}


def test_a_saved_variant_needs_no_catalogue_to_be_applied(tmp_path: Path) -> None:
    """A variant of an allowlisted model is applied before any catalogue exists."""
    controller = _controller(tmp_path)
    controller.compaction_model = "vendor/big-window#high"
    assert controller._catalogue is None
    assert controller._backend_compaction() == ("vendor/big-window#high", None)
