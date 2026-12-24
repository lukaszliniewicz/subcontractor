"""The service can keep its OpenCode sessions in a database of its own."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import (
    DATABASE_SEPARATE,
    DATABASE_SHARED,
    OpenCodeController,
    RunState,
    _backend_environment,
    _opencode_database,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


@pytest.fixture(autouse=True)
def _own_data_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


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
async def test_a_change_waits_for_the_service_restart(tmp_path: Path) -> None:
    """A backend restarted after a crash must still find the active sessions."""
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
    assert result["opencode_database_file"].endswith("/data/opencode/opencode.db")
    assert "subcontractor.db" in result["opencode_database_note"]
    assert f"OPENCODE_DB=subcontractor.db {binary} auth" in result["next_step"]
    assert await database_given() is None

    controller = _controller(tmp_path)
    controller.binary = str(binary)
    settings = controller.service_settings()
    assert settings["opencode_database_file"].endswith("/subcontractor.db")
    assert "opencode_database_note" not in settings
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
        "run_stopping": "interrupted",
    }
    snapshot = await controller.wait("run_done", wait_seconds=0)
    assert snapshot["output_text"] == "the report"
    assert "opencode_database='shared'" in snapshot["session_note"]
    assert controller.get_output("run_done")["ok"] is True

    refused: list[Callable[[], Awaitable[Any]]] = [
        lambda: controller.message("run_done", "go on", "queue"),
        lambda: controller.cancel("run_asking"),
        lambda: controller.set_subagents("run_done", "none"),
        lambda: controller.answer_input("run_asking", "f", answers={"a": "b"}),
    ]
    for operation in refused:
        with pytest.raises(ValueError, match="another OpenCode database"):
            await operation()
    deletion = await controller.delete_run("run_done")
    assert deletion["ok"] is False
    assert "another OpenCode database" in deletion["error"]
    assert "run_done" in controller._runs
    assert not controller._safe_to_prune(controller._runs["run_done"])

    # Switching back brings them within reach again, as they were: a pending
    # question and an unconfirmed cancellation are not settled by the detour.
    await controller.set_opencode_database(DATABASE_SHARED)
    controller = _controller(tmp_path)
    assert controller._elsewhere(controller._runs["run_done"]) is None
    assert controller._safe_to_prune(controller._runs["run_done"])
    assert controller._runs["run_asking"].phase == "needs_input"
    assert controller._runs["run_stopping"].phase == "cancel_unconfirmed"


@pytest.mark.asyncio
async def test_the_file_counts_not_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPENCODE_DB can change the file under one setting, or fix it under both."""
    monkeypatch.setenv("OPENCODE_DB", "a.db")
    controller = _controller(tmp_path)
    await controller.set_opencode_database(DATABASE_SEPARATE)
    controller = _controller(tmp_path)
    _add(controller, "a", phase="completed", database=controller._database_in_use)

    monkeypatch.setenv("OPENCODE_DB", "b.db")
    controller = _controller(tmp_path)
    note = controller._elsewhere(controller._runs["run_a"])
    assert note is not None
    assert f"OPENCODE_DB={tmp_path}/data/opencode/a.db" in note
    assert (await controller.delete_run("run_a"))["ok"] is False

    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "data" / "opencode" / "a.db"))
    await controller.set_opencode_database(DATABASE_SHARED)
    controller = _controller(tmp_path)
    assert controller._elsewhere(controller._runs["run_a"]) is None


def test_versions_without_the_setting_skip_runs_kept_elsewhere(
    tmp_path: Path,
) -> None:
    """They accept only schema version 1, and leave the rows of others alone."""
    controller = _controller(tmp_path)
    separate = _opencode_database(DATABASE_SEPARATE)
    _add(controller, "usual", phase="completed")
    _add(controller, "own", phase="completed", database=separate)
    assert controller._store is not None
    versions = {
        saved["run_id"]: saved["schema_version"]
        for saved in controller._store.load_all()
    }
    assert versions == {"run_usual": 1, "run_own": 2}
    assert _controller(tmp_path)._runs["run_own"].database == separate


@pytest.mark.asyncio
async def test_configure_service_sets_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from subcontractor import server  # noqa: PLC0415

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


def _expire(tmp_path: Path, *, name_no_file: bool = False) -> None:
    """Make every saved run old, optionally as earlier versions wrote them."""
    with sqlite3.connect(tmp_path / "state" / "runs.db") as db:
        db.execute("UPDATE runs SET updated_at = '2020-01-01 00:00:00'")
        if name_no_file:
            db.execute("UPDATE runs SET payload = json_remove(payload, '$.database')")


async def _no_sessions(method: str, url: str, **_: Any) -> httpx.Response:  # noqa: ANN401
    """OpenCode with an empty database."""
    request = httpx.Request(method, f"http://opencode{url}")
    if url == "/api/session/active":
        return httpx.Response(200, json={"data": {}}, request=request)
    if url.startswith("/api/session/"):
        response = httpx.Response(404, request=request)
        message = "not found"
        raise httpx.HTTPStatusError(message, request=request, response=response)
    return httpx.Response(200, json={"data": []}, request=request)


def _connect(controller: OpenCodeController) -> None:
    controller._ensure_server = AsyncMock()  # type: ignore[method-assign]
    controller._request = _no_sessions  # type: ignore[assignment, method-assign]


@pytest.mark.asyncio
async def test_a_new_opencode_db_does_not_expose_older_runs_to_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not finding their sessions in the new file must not count as deletion."""
    _add(_controller(tmp_path), "old", phase="completed")
    _expire(tmp_path, name_no_file=True)

    monkeypatch.setenv("OPENCODE_DB", "subcontractor.db")
    controller = _controller(tmp_path)
    _connect(controller)
    assert controller._elsewhere(controller._runs["run_old"]) is not None
    assert await controller.prune_expired_runs() == 0
    assert (await controller.delete_run("run_old"))["ok"] is False
    assert "run_old" in _controller(tmp_path)._runs

    # The same run, with the file it is taken to be in: retention applies.
    monkeypatch.delenv("OPENCODE_DB")
    controller = _controller(tmp_path)
    _connect(controller)
    assert await controller.prune_expired_runs() == 1


@pytest.mark.asyncio
async def test_runs_out_of_reach_do_not_hold_up_retention(tmp_path: Path) -> None:
    """There can be many, and they are the oldest, so they would come first."""
    controller = _controller(tmp_path)
    for number in range(25):
        _add(controller, f"a{number}", phase="completed")
    await controller.set_opencode_database(DATABASE_SEPARATE)
    controller = _controller(tmp_path)
    _add(controller, "z", phase="completed", database=controller._database_in_use)
    _expire(tmp_path)
    controller = _controller(tmp_path)
    _connect(controller)
    assert await controller.prune_expired_runs() == 1
    assert "run_z" not in controller._runs
    assert len(controller._runs) == 25
