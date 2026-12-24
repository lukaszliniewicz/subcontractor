# pyright: reportPrivateUsage=false
"""Native OpenCode session deletion, with ownership and activity safeguards."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunPhase, RunState
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path


class Reply:
    """A tiny decoded native OpenCode API response."""

    def __init__(self, data: object) -> None:
        """Keep the decoded envelope."""
        self.data = data

    def json(self) -> object:
        """Return the decoded envelope."""
        return self.data


class SessionApi:
    """Disposable in-memory native OpenCode session tree."""

    def __init__(self) -> None:
        """Track two MCP sessions and a separate unrelated OpenCode session."""
        self.sessions: dict[str, str | None] = {
            "ses_root": None,
            "ses_child": "ses_root",
            "ses_unrelated": None,
        }
        self.active: set[str] = set()
        self.pending: set[str] = set()
        self.jobs: list[dict[str, str]] = []
        self.session_times: dict[str, dict[str, int]] = {}
        self.session_directories: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_delete = False
        self.cascade = True

    async def request(  # noqa: C901, PLR0912 - bounded fake route dispatcher
        self,
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        """Implement just the native routes used during pruning."""
        self.calls.append((method, path))
        if path == "/api/session/active":
            return Reply({"data": {sid: {"type": "running"} for sid in self.active}})
        if path == "/api/experimental/job":
            return Reply({"data": self.jobs})
        if path == "/api/session":
            parent = kwargs["params"]["parentID"]
            data = [
                {"id": sid, "parentID": p}
                for sid, p in self.sessions.items()
                if p == parent
            ]
            return Reply({"data": data, "cursor": {"next": None}})
        if method == "DELETE" and path.startswith("/api/session/"):
            sid = path.removeprefix("/api/session/")
            if self.fail_delete:
                self._error(method, path, 503)
            if sid not in self.sessions:
                self._not_found(method, path)
            self.sessions.pop(sid)
            if self.cascade:
                for child, parent in list(self.sessions.items()):
                    if parent == sid:
                        self.sessions.pop(child)
            return Reply({"data": True})
        if path.startswith("/api/session/"):
            parts = path.split("/")
            sid = parts[3]
            if sid not in self.sessions:
                self._not_found(method, path)
            if len(parts) == 4:
                return Reply(
                    {
                        "data": {
                            "id": sid,
                            "parentID": self.sessions[sid],
                            "outcome": "succeeded",
                            **(
                                {"time": self.session_times[sid]}
                                if sid in self.session_times
                                else {}
                            ),
                            **(
                                {"directory": self.session_directories[sid]}
                                if sid in self.session_directories
                                else {}
                            ),
                        }
                    }
                )
            if parts[4] in ("inbox", "permission"):
                return Reply(
                    {
                        "data": [{"id": "pending"}] if sid in self.pending else [],
                    }
                )
        msg = f"unexpected native request: {method} {path}"
        raise AssertionError(msg)

    @staticmethod
    def _error(method: str, path: str, code: int) -> None:
        request = httpx.Request(method, f"http://localhost{path}")
        response = httpx.Response(code, request=request)
        msg = f"native backend returned HTTP {code}"
        raise httpx.HTTPStatusError(msg, request=request, response=response)

    def _not_found(self, method: str, path: str) -> None:
        self._error(method, path, 404)


def _old_run(
    tmp_path: Path, *, phase: RunPhase = "completed"
) -> tuple[OpenCodeController, RunState, SessionApi, RunStore]:
    db = tmp_path / "mcp" / "runs.sqlite3"
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=db,
        retention_days=7,
        prune_opencode=True,
    )
    run = RunState(
        "run_own",
        "ses_root",
        tmp_path,
        "plan",
        phase=phase,
        child_sessions={"ses_child"},
    )
    c._runs[run.run_id] = run
    for sid in run.all_sessions:
        c._session_to_run[sid] = run.run_id
    c._persist(run)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE runs SET updated_at=datetime('now','-8 days') WHERE run_id=?",
            (run.run_id,),
        )
    api = SessionApi()
    c._ensure_server = AsyncMock()  # type: ignore[method-assign]
    c._request = api.request  # type: ignore[method-assign]
    return c, run, api, RunStore(db)


@pytest.mark.asyncio
async def test_native_delete_removes_only_the_owned_session_tree(
    tmp_path: Path,
) -> None:
    """The entire native descendant tree is deleted before the MCP run."""
    c, run, api, store = _old_run(tmp_path)
    assert await c.prune_expired_runs() == 1
    assert api.sessions == {"ses_unrelated": None}
    assert ("DELETE", "/api/session/ses_root") in api.calls
    assert ("DELETE", "/api/session/ses_unrelated") not in api.calls
    assert not store.load_all()
    assert run.run_id not in c._runs
    assert all(sid not in c._session_to_run for sid in run.all_sessions)


@pytest.mark.asyncio
async def test_failed_opencode_delete_keeps_retryable_mcp_record(
    tmp_path: Path,
) -> None:
    """Never erase the ownership mapping if the native backend fails."""
    c, run, api, store = _old_run(tmp_path)
    api.fail_delete = True
    assert await c.prune_expired_runs() == 0
    assert run.run_id in c._runs
    assert run.pruning is False
    assert store.load_all()[0]["run_id"] == run.run_id
    api.fail_delete = False
    assert await c.prune_expired_runs() == 1
    assert not store.load_all()


@pytest.mark.asyncio
async def test_active_child_prevents_native_deletion(tmp_path: Path) -> None:
    """An otherwise completed root is protected when a descendant is busy."""
    c, run, api, store = _old_run(tmp_path)
    api.active.add("ses_child")
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert run.run_id in c._runs
    assert store.load_all()


@pytest.mark.parametrize("native_delete", [True, False])
@pytest.mark.asyncio
async def test_pending_child_job_protects_aged_run_and_its_ownership(
    tmp_path: Path, *, native_delete: bool
) -> None:
    c, run, api, store = _old_run(tmp_path, phase="failed")
    c.prune_opencode = native_delete
    api.jobs = [
        {
            "id": "sh_child",
            "shellID": "sh_child",
            "kind": "shell",
            "sessionID": "ses_child",
            "status": "running",
        }
    ]
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert store.load_all()[0]["run_id"] == run.run_id

    api.jobs.clear()
    assert await c.prune_expired_runs() == 1


@pytest.mark.asyncio
async def test_pending_child_permission_prevents_native_deletion(
    tmp_path: Path,
) -> None:
    """Undiscovered backend requests still block pruning."""
    c, run, api, _ = _old_run(tmp_path)
    api.pending.add("ses_child")
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert run.run_id in c._runs


@pytest.mark.asyncio
async def test_unrelated_mcp_root_cannot_be_pruned_as_descendant(
    tmp_path: Path,
) -> None:
    """A corrupted parent linkage cannot destroy another tracked root."""
    c, run, api, store = _old_run(tmp_path)
    api.sessions["ses_unrelated"] = "ses_root"
    another = RunState("run_other", "ses_unrelated", tmp_path, "plan")
    c._runs[another.run_id] = another
    c._session_to_run[another.session_id] = another.run_id
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert "ses_unrelated" in api.sessions
    assert store.load_all()[0]["run_id"] == run.run_id


@pytest.mark.asyncio
async def test_native_deletion_removes_orphan_child_if_root_missing(
    tmp_path: Path,
) -> None:
    """Delete a known leftover child even if an old root was already removed."""
    c, run, api, store = _old_run(tmp_path)
    api.sessions.pop("ses_root")
    assert await c.prune_expired_runs() == 1
    assert api.sessions == {"ses_unrelated": None}
    assert ("DELETE", "/api/session/ses_child") in api.calls
    assert store.load_all() == []
    assert run.run_id not in c._runs


@pytest.mark.asyncio
async def test_native_deletion_fallback_cleans_non_cascaded_children(
    tmp_path: Path,
) -> None:
    """Unexpected lack of cascade must not leave a child behind."""
    c, _, api, store = _old_run(tmp_path)
    api.cascade = False
    assert await c.prune_expired_runs() == 1
    assert api.sessions == {"ses_unrelated": None}
    assert ("DELETE", "/api/session/ses_child") in api.calls
    assert store.load_all() == []


@pytest.mark.asyncio
async def test_prune_blocks_new_messages_during_native_delete(tmp_path: Path) -> None:
    """No new prompt can race with a destructive session cleanup."""
    c, run, api, _ = _old_run(tmp_path)
    entered = asyncio.Event()
    resume = asyncio.Event()
    original = api.request

    async def blocked(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        if method == "DELETE" and path == "/api/session/ses_root":
            entered.set()
            await resume.wait()
        return await original(method, path, **kwargs)

    c._request = blocked  # type: ignore[method-assign]
    pruning = asyncio.create_task(c.prune_expired_runs())
    await asyncio.wait_for(entered.wait(), timeout=1)
    try:
        answer = await c.message(run.run_id, "do not send", "queue")
        assert answer["ok"] is False
        assert "pruned" in answer["error"]
    finally:
        resume.set()
    assert await pruning == 1


@pytest.mark.asyncio
async def test_new_descendant_is_saved_before_irreversible_native_delete(
    tmp_path: Path,
) -> None:
    """A failed deletion must retain every child newly discovered in the API."""
    c, run, api, store = _old_run(tmp_path)
    api.sessions["ses_grandchild"] = "ses_child"
    api.fail_delete = True
    assert await c.prune_expired_runs() == 0
    assert "ses_grandchild" in run.child_sessions
    assert "ses_grandchild" in store.load_all()[0]["children"]
    assert c._session_to_run["ses_grandchild"] == run.run_id
    api.fail_delete = False
    # Archival lineage metadata does not reset the retention timestamp:
    # native cleanup and MCP-row deletion are immediately retryable.
    assert await c.prune_expired_runs() == 1
    assert api.sessions == {"ses_unrelated": None}


@pytest.mark.asyncio
async def test_corrupted_known_child_cannot_delete_another_native_root(
    tmp_path: Path,
) -> None:
    """Stored child references require backend parentage within the root tree."""
    c, run, api, store = _old_run(tmp_path)
    api.sessions["ses_child"] = "ses_unrelated"
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert run.run_id in c._runs
    assert store.load_all()


@pytest.mark.asyncio
async def test_persisted_busy_flag_blocks_cross_process_native_deletion(
    tmp_path: Path,
) -> None:
    """Process-local active map is insufficient when a foreign worker is busy."""
    c, run, api, store = _old_run(tmp_path)
    api.session_times["ses_child"] = {"busy": 2_000, "idle": 1_900}
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert run.run_id in c._runs
    assert store.load_all()


@pytest.mark.asyncio
async def test_moved_child_session_blocks_deletion_of_old_root(
    tmp_path: Path,
) -> None:
    """Do not delete a subtree after a descendant moves to another directory."""
    c, run, api, store = _old_run(tmp_path)
    api.session_directories["ses_child"] = "/another-project"
    assert await c.prune_expired_runs() == 0
    assert not any(method == "DELETE" for method, _ in api.calls)
    assert run.run_id in c._runs
    assert store.load_all()


@pytest.mark.asyncio
async def test_new_child_is_not_adopted_when_backend_parentage_disagrees(
    tmp_path: Path,
) -> None:
    """Validate child parentage before persisting a newly discovered ID."""
    c, run, api, store = _old_run(tmp_path)
    api.sessions["ses_new"] = "ses_root"
    native_request = api.request

    async def parent_mismatch(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Reply:
        if method == "GET" and path == "/api/session/ses_new":
            return Reply(
                {
                    "data": {
                        "id": "ses_new",
                        "parentID": "ses_unrelated",
                        "outcome": "succeeded",
                    }
                }
            )
        return await native_request(method, path, **kwargs)

    c._request = parent_mismatch  # type: ignore[method-assign]
    assert await c.prune_expired_runs() == 0
    assert "ses_new" not in run.child_sessions
    assert "ses_new" not in store.load_all()[0]["children"]
    assert not any(method == "DELETE" for method, _ in api.calls)


@pytest.mark.asyncio
async def test_newly_discovered_child_prunes_in_one_successful_sweep(
    tmp_path: Path,
) -> None:
    """A discovered child may be saved without postponing MCP-row deletion."""
    c, run, api, store = _old_run(tmp_path)
    api.sessions["ses_grandchild"] = "ses_child"
    assert await c.prune_expired_runs() == 1
    assert api.sessions == {"ses_unrelated": None}
    assert run.run_id not in c._runs
    assert store.load_all() == []
