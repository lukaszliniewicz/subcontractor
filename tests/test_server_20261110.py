# pyright: reportPrivateUsage=false
"""Bounded filesystem discovery and asynchronous MCP server regressions."""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState

if TYPE_CHECKING:
    from subcontractor.controller import RunPhase


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:  # noqa: ANN401
    """Import server with a private database and no host OpenCode profiles.

    The developer's own OpenCode config may give ``plan`` an explicit model
    outside the default allowlist, which would refuse the launches below.
    """
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "state" / "runs.sqlite3")
    )
    server = importlib.import_module("subcontractor.server")
    monkeypatch.setattr(server, "OPENCODE_AGENT_DIRS", (tmp_path / "no-agents",))
    monkeypatch.setattr(server, "OPENCODE_CONFIG", tmp_path / "no-config.json")
    monkeypatch.setattr(server, "OPENCODE_CONFIG_JSONC", tmp_path / "no-config.jsonc")
    return server


@pytest.mark.asyncio
async def test_list_runs_cursor_survives_pruning_and_timestamp_ties(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    service: Any,  # noqa: ANN401
) -> None:
    """Pages keep their position even when the previous page's anchor is gone."""
    controller = OpenCodeController("opencode", "provider/model")
    monkeypatch.setattr(service, "controller", controller)
    entries: tuple[tuple[str, RunPhase], ...] = (
        ("run_d", "running"),
        ("run_c", "completed"),
        ("run_b", "completed"),
        ("run_a", "completed"),
    )
    for run_id, phase in entries:
        controller._runs[run_id] = RunState(
            run_id,
            f"session_{run_id}",
            tmp_path,
            "plan",
            created_at=100,
            phase=phase,
        )

    inventory = json.loads(await service.list_runs())
    assert len(inventory["runs"]) == 4
    assert "next_cursor" not in inventory
    page = json.loads(await service.list_runs(status="completed", limit=2))
    assert [run["run_id"] for run in page["runs"]] == ["run_c", "run_b"]
    del controller._runs["run_b"]
    final = json.loads(
        await service.list_runs(status="completed", cursor=page["next_cursor"])
    )
    assert [run["run_id"] for run in final["runs"]] == ["run_a"]
    assert final["next_cursor"] is None
    assert not json.loads(await service.list_runs(cursor="nan:run_b"))["ok"]


@pytest.mark.asyncio
async def test_doctor_reports_retained_failure_separately_from_api_health(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    service: Any,  # noqa: ANN401
) -> None:
    """A successful backend check must preserve evidence of a failed model run."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._runs["run_failed"] = RunState(
        "run_failed",
        "session_failed",
        tmp_path,
        "plan",
        model="provider/model",
        phase="failed",
        error="Usage limit reached [provider.go-limit, HTTP 429]",
    )
    probe = AsyncMock(return_value={"version": "2.3"})
    monkeypatch.setattr(controller, "health", probe)
    jobs_api = AsyncMock(return_value=False)
    monkeypatch.setattr(controller, "background_job_api_available", jobs_api)
    offered = AsyncMock(return_value={"opencode/gratis": frozenset()})
    monkeypatch.setattr(controller, "model_catalogue", offered)
    controller._free_models = frozenset({"opencode/gratis"})
    monkeypatch.setattr(service, "controller", controller)
    process = Mock(returncode=0, communicate=AsyncMock(return_value=(b"2.3\n", b"")))
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )

    result = json.loads(await service.doctor())
    assert result["ok"] is True
    assert result["api_ok"] is True
    assert result["model_available"] is False
    [problem] = result["problems"]
    assert controller.model_policy.default in problem
    assert "opencode/gratis" in problem
    assert result["background_jobs_api"] is False
    [failure] = result["recent_failed_runs"]
    assert failure["run_id"] == "run_failed"
    assert "HTTP 429" in failure["error"]
    assert "path" not in failure
    probe.assert_awaited_once()
    jobs_api.assert_awaited_once()

    # The question is what new runs will use, also if that changes meanwhile.
    first, second = "provider/first", "provider/second"

    async def changes(_model: str) -> dict[str, frozenset[str]]:
        controller.model_policy.default = second
        return {first: frozenset()}

    controller.model_policy.default = first
    monkeypatch.setattr(controller, "catalogue_with", changes)
    result = json.loads(await service.doctor())
    assert (result["model"], result["model_available"]) == (second, False)
    # A list that did not arrive is no reason to say that all is well.
    silent = AsyncMock(side_effect=httpx.ReadTimeout(""))
    monkeypatch.setattr(controller, "catalogue_with", silent)
    result = json.loads(await service.doctor())
    assert result["model_available"] is None
    assert "could not be checked" in result["problems"][0]
    monkeypatch.setattr(controller, "catalogue_with", offered)

    # Whether Codex can be used is another question than whether it is named.
    controller.model_policy.default = "codex/some-model"
    result = json.loads(await service.doctor())
    assert result["model_available"] is False
    assert "Codex, which is off" in result["problems"][0]
    controller.codex_enabled = True
    assert json.loads(await service.doctor())["model_available"] is None
    offered.return_value = {"codex/other-model": frozenset()}
    assert json.loads(await service.doctor())["model_available"] is False
    offered.return_value = {"codex/some-model": frozenset()}
    assert json.loads(await service.doctor())["model_available"] is True


@pytest.mark.asyncio
async def test_attention_wait_allows_longer_budget_without_changing_activity_limit(
    monkeypatch: pytest.MonkeyPatch,
    service: Any,  # noqa: ANN401
) -> None:
    wait = AsyncMock(return_value={"status": "completed"})
    monkeypatch.setattr(service.controller, "wait", wait)
    monkeypatch.setattr(service, "MAX_WAIT_S", 50)
    monkeypatch.setattr(service, "MAX_ATTENTION_WAIT_S", 600)

    await service.wait_agent("run_a", wait_s=120, cursor=7, until="attention")
    wait.assert_awaited_once_with(
        "run_a", wait_seconds=120, cursor=7, until="attention"
    )
    wait.reset_mock()

    await service.wait_agent("run_a", wait_s=120, cursor=7)
    wait.assert_awaited_once_with("run_a", wait_seconds=50, cursor=7, until="activity")


def test_search_budget_caps_negative_query(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    service: Any,  # noqa: ANN401
) -> None:
    """Even zero-match searches must stop after the configured entry budget."""
    for index in range(15):
        (tmp_path / f"entry_{index}").mkdir()
    monkeypatch.setattr(service, "SEARCH_MAX_ENTRIES", 4)
    results, truncated, errors = service._find_paths_sync(
        "never_found", tmp_path, "directory", 4, 50
    )
    assert results == []
    assert truncated is True
    assert errors == 0


def test_search_ignores_dependency_directories(
    tmp_path: Path,
    service: Any,  # noqa: ANN401
) -> None:
    """A large dependency tree cannot overwhelm ordinary project discovery."""
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "hidden_repository").mkdir()
    (tmp_path / "real_repository").mkdir()
    results, truncated, _ = service._find_paths_sync(
        "repository", tmp_path, "directory", 4, 50
    )
    assert [item["name"] for item in results] == ["real_repository"]
    assert truncated is False


@pytest.mark.asyncio
async def test_invalid_workdir_lookup_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    service: Any,  # noqa: ANN401
) -> None:
    """Slow fallback discovery must run off-thread while other clients make progress."""

    def slow_resolution(path: str) -> Path:
        del path
        time.sleep(0.15)
        return Path("/tmp")

    monkeypatch.setattr(service, "_resolve_workdir", slow_resolution)
    fake_start: AsyncMock = AsyncMock(return_value={"ok": True, "run_id": "sample"})
    monkeypatch.setattr(service.controller, "start", fake_start)
    job = asyncio.create_task(service.run_agent("inspect", "/missing", wait_s=0))
    await asyncio.sleep(0.01)
    assert job.done() is False
    # A task on the same event loop should wake promptly despite the filesystem scan.
    tick = time.monotonic()
    await asyncio.sleep(0.01)
    assert time.monotonic() - tick < 0.1
    response = await asyncio.wait_for(job, timeout=1)
    assert '"ok": true' in cast("str", response)
    fake_start.assert_awaited_once()
