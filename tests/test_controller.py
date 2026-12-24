# pyright: reportPrivateUsage=false

import asyncio
import os
import time
from pathlib import Path

import pytest

from subcontractor.controller import (
    OpenCodeController,
    RunState,
    _assistant_text_from_messages,
    _tool_events_from_message,
)


def test_split_model_with_variant() -> None:
    controller = OpenCodeController("opencode", "provider/model#high")
    assert controller.provider_id == "provider"
    assert controller.model_id == "model"
    assert controller.model_variant == "high"
    assert controller._model_body() == {
        "providerID": "provider",
        "id": "model",
        "variant": "high",
    }


def test_split_model_without_variant() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    assert controller._model_body() == {"providerID": "provider", "id": "model"}


def test_assistant_text_joins_v2_content() -> None:
    messages = [
        {"type": "user", "text": "hi"},
        {
            "type": "assistant",
            "content": [
                {"type": "reasoning", "text": "thinking"},
                {"type": "text", "text": "hello"},
                {"type": "tool", "name": "read"},
                {"type": "text", "text": " world"},
            ],
        },
        {
            "type": "assistant",
            "content": [{"type": "text", "text": "second turn"}],
        },
    ]
    assert _assistant_text_from_messages(messages) == "hello world\n\nsecond turn"


def test_tool_events_use_v2_name_field() -> None:
    message = {
        "type": "assistant",
        "content": [
            {
                "type": "tool",
                "id": "call_1",
                "name": "read",
                "state": {"status": "completed"},
            },
            {"type": "text", "text": "done"},
        ],
    }
    assert _tool_events_from_message(message) == [
        {"tool": "read", "status": "completed", "call_id": "call_1"}
    ]


def test_snapshot_is_incremental() -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        run_id="run_1",
        session_id="ses_1",
        directory=Path("/tmp"),
        agent="plan",
    )
    run.activity.extend(
        [
            {"seq": 0, "type": "step.start"},
            {"seq": 1, "type": "tool", "data": {"tool": "read"}},
        ]
    )

    first = controller._snapshot(run, 0)
    assert first["cursor"] == 2
    assert len(first["activity"]) == 2

    run.activity.append({"seq": 2, "type": "step.start"})
    second = controller._snapshot(run, 2)
    assert second["cursor"] == 3
    assert second["activity"] == [{"seq": 2, "type": "step.start"}]


@pytest.mark.asyncio
async def test_backend_process_does_not_inherit_service_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Agents must not see the MCP's state database, allowlist or limits."""
    monkeypatch.setenv("OPENCODE_SUBAGENTS_ALLOWED_ROOTS", "/srv/private")
    monkeypatch.setenv("OPENCODE_SUBAGENTS_MODEL", "provider/secret-default")
    monkeypatch.setenv("OPENCODE_SUBAGENTS_MAX_CONCURRENT_RUNS", "20")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("SUBAGENTS_UNRELATED", "kept")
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
    assert not [name for name in child_env if name.startswith("OPENCODE_SUBAGENTS_")]
    assert child_env["OPENCODE_CONFIG_DIR"] == str(tmp_path / "config")
    assert child_env["SUBAGENTS_UNRELATED"] == "kept"
    assert "PATH" in child_env


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if not Path("/proc/self/stat").exists():
        return True  # no procfs: the signal is all there is to go on
    # A reaped-later zombie counts as gone, and so does a process that exits
    # between the signal and the read.
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


@pytest.mark.asyncio
async def test_stopping_the_backend_stops_what_it_started(tmp_path: Path) -> None:
    """A shell the backend started does not outlive it."""
    binary = tmp_path / "fake-opencode"
    binary.write_text(
        '#!/bin/sh\nsleep 300 &\necho $! > "$0.child"\nwhile :; do sleep 1; done\n',
        encoding="utf-8",
    )
    binary.chmod(0o700)
    controller = OpenCodeController(
        str(binary), "provider/model", startup_timeout_s=1.5
    )
    with pytest.raises(RuntimeError, match="did not print its password"):
        await controller._ensure_server()
    child = int((tmp_path / "fake-opencode.child").read_text())
    for _ in range(50):
        if not _alive(child):
            break
        await asyncio.sleep(0.05)
    assert not _alive(child)


@pytest.mark.asyncio
async def test_backend_startup_gives_way_to_shutdown(tmp_path: Path) -> None:
    """close() does not wait out a backend that is still starting."""
    binary = tmp_path / "fake-opencode"
    binary.write_text("#!/bin/sh\nwhile :; do sleep 1; done\n", encoding="utf-8")
    binary.chmod(0o700)
    controller = OpenCodeController(
        str(binary), "provider/model", startup_timeout_s=60.0
    )
    starting = asyncio.create_task(controller._ensure_server())
    await asyncio.sleep(0.3)
    started = time.monotonic()
    await controller.close()
    with pytest.raises(RuntimeError, match="shutting down"):
        await starting
    assert time.monotonic() - started < 10


@pytest.mark.asyncio
async def test_a_failed_start_repeats_what_opencode_said(tmp_path: Path) -> None:
    """An exit code alone tells nobody what to fix; a password is not repeated."""
    binary = tmp_path / "opencode"
    binary.write_text("#!/bin/sh\necho 'Error: config is invalid'\nexit 1\n")
    binary.chmod(0o755)
    controller = OpenCodeController(str(binary), "provider/model")
    with pytest.raises(RuntimeError, match="code 1: Error: config is invalid"):
        await controller._ensure_server()
    missing = OpenCodeController(str(tmp_path / "nothing"), "provider/model")
    with pytest.raises(RuntimeError, match=r"https://opencode\.ai"):
        await missing._ensure_server()
