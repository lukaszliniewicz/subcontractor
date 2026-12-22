"""The service can keep its OpenCode sessions in a database of its own."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from controller import (
    DATABASE_SEPARATE,
    DATABASE_SHARED,
    OpenCodeController,
    RunState,
    _backend_environment,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def _controller(tmp_path: Path) -> OpenCodeController:
    return OpenCodeController(
        "opencode", "vendor/model", state_path=tmp_path / "state" / "runs.db"
    )


def _add(controller: OpenCodeController, name: str, **fields: Any) -> RunState:  # noqa: ANN401
    run = RunState(f"run_{name}", f"ses_{name}", Path(), "build", **fields)
    controller._runs[run.run_id] = run
    controller._persist(run)
    return run


def test_the_backend_gets_its_own_database_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    assert "OPENCODE_DB" not in _backend_environment()[0]
    separate = _backend_environment(None, DATABASE_SEPARATE)[0]
    # Relative: OpenCode resolves it in its data folder, so tests that move
    # that folder never open the real file.
    assert separate["OPENCODE_DB"] == "subcontractor.db"
    monkeypatch.setenv("OPENCODE_DB", "/elsewhere/mine.db")
    for database in (DATABASE_SHARED, DATABASE_SEPARATE):
        environment = _backend_environment(None, database)[0]
        assert environment["OPENCODE_DB"] == "/elsewhere/mine.db"


@pytest.mark.asyncio
async def test_a_change_waits_for_the_service_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backend restarted after a crash must still find the active sessions."""
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    binary = tmp_path / "fake-opencode"
    binary.write_text('#!/bin/sh\nenv -0 > "$0.env"\nexit 3\n', encoding="utf-8")
    binary.chmod(0o700)

    async def database_given() -> str | None:
        with pytest.raises(RuntimeError, match="exited with code 3"):
            await controller._ensure_server()
        dumped = (tmp_path / "fake-opencode.env").read_text(encoding="utf-8")
        entries = (entry.partition("=") for entry in dumped.split("\0"))
        return {key: value for key, _, value in entries}.get("OPENCODE_DB")

    controller = _controller(tmp_path)
    controller.binary = str(binary)
    refused = await controller.set_opencode_database("both")
    assert refused["ok"] is False
    result = await controller.set_opencode_database(" separate ")
    assert result["opencode_database"] == DATABASE_SEPARATE
    assert result["opencode_database_in_use"] == DATABASE_SHARED
    assert "OPENCODE_DB=subcontractor.db opencode auth login" in result["next_step"]
    assert await database_given() is None

    controller = _controller(tmp_path)
    controller.binary = str(binary)
    assert "opencode_database_in_use" not in controller.service_settings()
    assert await database_given() == "subcontractor.db"


@pytest.mark.asyncio
async def test_runs_left_in_the_other_database_can_only_be_read(
    tmp_path: Path,
) -> None:
    """Above all, "session not found" there must not pass for a deletion."""
    controller = _controller(tmp_path)
    _add(controller, "done", phase="completed", result="the report")
    _add(controller, "asking", phase="needs_input", pending_inputs={"f": {"id": "f"}})
    _add(controller, "stopping", phase="cancel_unconfirmed", cancel_requested=True)
    await controller.set_opencode_database(DATABASE_SEPARATE)

    controller = _controller(tmp_path)

    async def unreachable(method: str, url: str, **_: Any) -> None:  # noqa: ANN401
        message = f"unexpected request {method} {url}"
        raise AssertionError(message)

    controller._request = unreachable  # type: ignore[assignment, method-assign]
    phases = {run.run_id: run.phase for run in controller._runs.values()}
    assert phases == {
        "run_done": "completed",
        "run_asking": "interrupted",
        "run_stopping": "cancelled",
    }
    snapshot = await controller.wait("run_done", wait_seconds=0)
    assert snapshot["output_text"] == "the report"
    assert "shared database" in snapshot["session_note"]
    assert controller.get_output("run_done")["ok"] is True

    refused: list[Callable[[], Awaitable[Any]]] = [
        lambda: controller.message("run_done", "go on", "queue"),
        lambda: controller.cancel("run_asking"),
        lambda: controller.set_subagents("run_done", "none"),
        lambda: controller.answer_input("run_asking", "f", answers={"a": "b"}),
    ]
    for operation in refused:
        with pytest.raises(ValueError, match="shared database"):
            await operation()
    deletion = await controller.delete_run("run_done")
    assert deletion["ok"] is False
    assert "shared database" in deletion["error"]
    assert "run_done" in controller._runs
    assert not controller._safe_to_prune(controller._runs["run_done"])

    # Switching back brings them within reach again.
    await controller.set_opencode_database(DATABASE_SHARED)
    controller = _controller(tmp_path)
    assert controller._elsewhere(controller._runs["run_done"]) is None
    assert controller._safe_to_prune(controller._runs["run_done"])


def test_a_run_remembers_its_database(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    _add(controller, "own", phase="completed", database=DATABASE_SEPARATE)
    assert _controller(tmp_path)._runs["run_own"].database == DATABASE_SEPARATE
    assert RunState("run_a", "ses_a", Path(), "build").database == DATABASE_SHARED


@pytest.mark.asyncio
async def test_configure_service_sets_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server  # noqa: PLC0415

    controller = _controller(tmp_path)
    monkeypatch.setattr(server, "controller", controller)
    changed = json.loads(
        await server.configure_service(opencode_database=DATABASE_SEPARATE)
    )
    assert changed["ok"] is True
    assert changed["opencode_database"] == DATABASE_SEPARATE
    assert "next_step" in changed
    saved = json.loads(await server.configure_service())
    assert saved["opencode_database"] == DATABASE_SEPARATE
