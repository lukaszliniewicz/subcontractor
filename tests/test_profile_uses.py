# pyright: reportPrivateUsage=false
"""Cross-process, durable lifecycle fencing for MCP-owned agent profiles."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from pathlib import Path


def test_second_store_cannot_update_or_delete_used_profile(tmp_path: Path) -> None:
    """Both deployments consult one durable registry, never local memory alone."""
    first = ProfileStore(tmp_path / "shared")
    second = ProfileStore(tmp_path / "shared")
    first.create("reviewer", "Shared profile", "Review without modifying files")
    reservation = first.reserve_use("reviewer")
    assert reservation is not None
    reservation.bind("run_a", "ses_a")
    assert second.list_uses("reviewer")[0]["run_id"] == "run_a"
    with pytest.raises(ValueError, match="unresolved run reservation"):
        second.update("reviewer", expected_revision=1, description="Changed")
    with pytest.raises(ValueError, match="unresolved run reservation"):
        second.delete("reviewer", expected_revision=1, confirm=True)
    assert (first.agent_dir / "mcp-reviewer.md").exists()
    reservation.release()
    assert second.list_uses("reviewer") == []
    assert second.update("reviewer", expected_revision=1, steps=40)["revision"] == 2
    assert second.delete("reviewer", expected_revision=2, confirm=True)["deleted"]


def test_crashed_process_leaves_an_explicit_uncertain_reservation(
    tmp_path: Path,
) -> None:
    """A crashed orchestrator cannot silently free a potentially live session."""
    directory = tmp_path / "abandoned"
    owner = ProfileStore(directory)
    owner.create("agent", "Crash-safe", "Do not remove during work")
    script = """
import os,sys
from pathlib import Path
from subcontractor.profile_store import ProfileStore
store=ProfileStore(Path(sys.argv[1]))
entry=store.reserve_use('agent')
assert entry is not None
entry.bind('run_crashed', 'ses_might_be_busy')
os._exit(0)
"""
    proc = subprocess.run(  # noqa: S603 - controlled isolated Python child
        [sys.executable, "-c", script, str(directory)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    restarted = ProfileStore(directory)
    rows = restarted.list_uses("agent")
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run_crashed"
    assert rows[0]["session_id"] == "ses_might_be_busy"
    with pytest.raises(ValueError, match="unresolved"):
        restarted.delete("agent", expected_revision=1, confirm=True)


def test_abrupt_reservation_without_native_session_stays_blocked(
    tmp_path: Path,
) -> None:
    """Unknown result of session.create cannot be declared safe by a PID check."""
    store = ProfileStore(tmp_path / "unverified")
    store.create("agent", "Unknown outcome", "Do not guess")
    reservation = store.reserve_use("agent")
    assert reservation is not None
    reservation.creation_attempted = True
    del reservation
    rows = ProfileStore(store.agent_dir).list_uses("agent")
    assert len(rows) == 1
    assert rows[0]["session_id"] is None
    with pytest.raises(ValueError, match="unresolved"):
        store.delete("agent", expected_revision=1, confirm=True)


def test_profile_use_registry_is_private_and_file_safe(tmp_path: Path) -> None:
    """Private SQLite ownership never follows an attacker-supplied symlink."""
    store = ProfileStore(tmp_path / "private")
    store.create("test", "Private", "Do not change")
    reservation = store.reserve_use("test")
    assert reservation is not None
    file_mode = store.uses_path.stat().st_mode & 0o777
    assert file_mode == 0o600
    reservation.release()


def test_confirmed_terminal_run_releases_a_cross_process_reservation(
    tmp_path: Path,
) -> None:
    """Durable completion precedes release; another controller can then edit."""
    store = ProfileStore(tmp_path / "terminal")
    store.create("reviewer", "Reviewer", "Read")
    reservation = store.reserve_use("reviewer")
    assert reservation is not None
    reservation.bind("run_one", "ses_one")
    c = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=tmp_path / "state" / "runs.db",
    )
    run = RunState(
        "run_one",
        "ses_one",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        profile_use=reservation,
    )
    c._runs[run.run_id] = run
    c._notify(run)
    assert reservation.released is True
    assert store.list_uses("reviewer") == []
    assert ProfileStore(store.agent_dir).delete(
        "reviewer", expected_revision=1, confirm=True
    )["deleted"]


def test_update_refuses_to_clobber_used_profile_in_a_separate_process(
    tmp_path: Path,
) -> None:
    """Use independent processes so a per-instance boolean cannot pass."""
    directory = tmp_path / "multiprocess"
    store = ProfileStore(directory)
    store.create("agent", "Shared", "Read carefully")
    child = """
import sys
from pathlib import Path
from subcontractor.profile_store import ProfileStore
store=ProfileStore(Path(sys.argv[1]))
reservation=store.reserve_use('agent')
assert reservation is not None
reservation.bind('run_other_process', 'ses_other_process')
print('ready', flush=True)
sys.stdin.readline()
reservation.release()
"""
    proc = subprocess.Popen(  # noqa: S603 - isolated Python with fixed script
        [sys.executable, "-c", child, str(directory)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        with pytest.raises(ValueError, match="unresolved"):
            store.update("agent", expected_revision=1, instructions="Do not overwrite")
        with pytest.raises(ValueError, match="unresolved"):
            store.delete("agent", expected_revision=1, confirm=True)
    finally:
        if proc.stdin is not None:
            proc.stdin.write("\n")
            proc.stdin.flush()
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0, (stdout, stderr)
    assert store.list_uses("agent") == []
    assert store.delete("agent", expected_revision=1, confirm=True)["deleted"]


def test_unknown_managed_name_does_not_create_a_reservation(tmp_path: Path) -> None:
    """Do not adopt native user-managed mcp-* files outside our manifest."""
    store = ProfileStore(tmp_path / "unknown")
    native = store.agent_dir / "mcp-native.md"
    native.write_text("Unmanaged native file")
    assert store.reserve_use("native") is None
    assert store.list_uses() == []
    assert (
        json.loads(store.manifest.read_text())
        == {
            "schema_version": 1,
            "profiles": {},
        }
        if store.manifest.exists()
        else True
    )


def test_reconcile_only_provably_terminal_durable_runs(tmp_path: Path) -> None:
    """Recover a crash between durable completion and reservation release."""
    from subcontractor.state_store import RunStore  # noqa: PLC0415 - isolated persistence fixture

    store = ProfileStore(tmp_path / "reconcile")
    store.create("reviewer", "Review", "Read-only")
    db = RunStore(tmp_path / "runs" / "saved.sqlite3")
    good = store.reserve_use("reviewer")
    assert good is not None
    good.bind("run_good", "ses_good", db.path)
    db.save(
        {
            "run_id": "run_good",
            "session_id": "ses_good",
            "agent": "mcp-reviewer",
            "phase": "completed",
            "pending_permissions": {},
        }
    )
    uncertain = store.reserve_use("reviewer")
    assert uncertain is not None
    uncertain.bind("run_uncertain", "ses_uncertain", db.path)
    db.save(
        {
            "run_id": "run_uncertain",
            "session_id": "ses_uncertain",
            "agent": "mcp-reviewer",
            "phase": "interrupted",
            "pending_permissions": {},
        }
    )
    unbound = store.reserve_use("reviewer")
    assert unbound is not None
    outcome = ProfileStore(store.agent_dir).reconcile_uses("reviewer")
    assert outcome["cleared"] == [good.token]
    assert {entry["token"] for entry in outcome["unresolved"]} == {
        uncertain.token,
        unbound.token,
    }
    with pytest.raises(ValueError, match="unresolved"):
        store.delete("reviewer", expected_revision=1, confirm=True)
    assert store.list_uses("reviewer") == outcome["unresolved"]


def test_reconcile_rejects_mismatched_session_and_failed_prompt(
    tmp_path: Path,
) -> None:
    """A forged terminal row or ambiguous initial prompt cannot free a lease."""
    from subcontractor.state_store import RunStore  # noqa: PLC0415

    store = ProfileStore(tmp_path / "mismatch")
    store.create("reviewer", "Review", "Read-only")
    db = RunStore(tmp_path / "mismatch-db" / "state.sqlite3")
    lease = store.reserve_use("reviewer")
    assert lease is not None
    lease.bind("run_a", "ses_real", db.path)
    db.save(
        {
            "run_id": "run_a",
            "session_id": "ses_other",
            "agent": "mcp-reviewer",
            "phase": "completed",
        }
    )
    outcome = store.reconcile_uses("reviewer")
    assert outcome["cleared"] == []
    assert len(outcome["unresolved"]) == 1
    db.save(
        {
            "run_id": "run_a",
            "session_id": "ses_real",
            "agent": "mcp-reviewer",
            "phase": "failed",
            "error": "initial prompt failed; session may be recoverable",
        }
    )
    assert store.reconcile_uses()["cleared"] == []


@pytest.mark.asyncio
async def test_resumed_message_reacquires_a_cross_deployment_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Deleting a profile cannot race a new turn on a formerly completed run."""
    from unittest.mock import AsyncMock  # noqa: PLC0415

    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    controller = OpenCodeController(
        "opencode",
        "provider/model",
        state_path=tmp_path / "state" / "runs.db",
    )
    run = RunState(
        "run_resumed",
        "ses_resumed",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    controller._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", controller)
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def pending_dispatch(
        session: str, text: str, delivery: str
    ) -> dict[str, object]:
        assert session == "ses_resumed"
        assert text == "continue safely"
        assert delivery == "queue"
        entered.set()
        await proceed.wait()
        return {}

    monkeypatch.setattr(controller, "_post_prompt", pending_dispatch)
    monkeypatch.setattr(controller, "_poll", AsyncMock())
    sender = asyncio.create_task(
        server.message_agent("run_resumed", "continue safely", "queue")
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    try:
        assert len(ProfileStore(store.agent_dir).list_uses("reviewer")) == 1
        with pytest.raises(ValueError, match="unresolved"):
            ProfileStore(store.agent_dir).delete(
                "reviewer", expected_revision=1, confirm=True
            )
    finally:
        proceed.set()
    assert json.loads(await sender)["ok"] is True
    assert run.profile_use is not None
    # This fixture mocks the native poll; mark its completion as verified.
    run.awaiting_fresh_idle = False
    run.phase = "completed"
    controller._notify(run)
    await controller.drain_profile_releases()
    assert store.list_uses("reviewer") == []
    assert store.delete("reviewer", expected_revision=1, confirm=True)["deleted"]


@pytest.mark.asyncio
async def test_deleted_managed_profile_cannot_be_resumed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Old run IDs do not resurrect a profile that was intentionally removed."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("reviewer", "Review", "Read-only")
    store.delete("reviewer", expected_revision=1, confirm=True)
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_closed",
        "ses_closed",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        managed_profile=True,
    )
    controller._runs[run.run_id] = run
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "controller", controller)
    response = json.loads(await server.message_agent(run.run_id, "continue", "queue"))
    assert response["ok"] is False
    assert "removed" in response["error"]
    assert store.list_uses() == []


@pytest.mark.asyncio
async def test_mixed_version_rollout_gate_disables_all_profile_mutations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Prevent native profile writes before both deployments are coordinated."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    store = ProfileStore(tmp_path / "profiles")
    store.create("protected", "Protected", "Leave alone")
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "PROFILE_MUTATIONS_ENABLED", False)
    created = json.loads(
        await server.create_profile("other", "Other", "Should not be created")
    )
    updated = json.loads(
        await server.update_profile("protected", expected_revision=1, steps=30)
    )
    deleted = json.loads(
        await server.delete_profile("protected", expected_revision=1, confirm=True)
    )
    assert all(
        not result["ok"] and "disabled" in result["error"]
        for result in (created, updated, deleted)
    )
    assert store.get("protected")["revision"] == 1
    assert not (store.agent_dir / "mcp-other.md").exists()


@pytest.mark.asyncio
async def test_pre_dispatch_connection_error_releases_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed connection cannot create a session and must not block a profile."""
    from unittest.mock import AsyncMock  # noqa: PLC0415

    import httpx  # noqa: PLC0415

    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    profiles = ProfileStore(tmp_path / "profiles")
    profiles.create("reviewer", "Review", "No edits")
    c = OpenCodeController(
        "opencode", "provider/model", state_path=tmp_path / "state" / "runs.db"
    )
    monkeypatch.setattr(server, "PROFILE_STORE", profiles)
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(
        server, "_effective_model_for_agent", AsyncMock(return_value="provider/model")
    )
    monkeypatch.setattr(c, "_ensure_server", AsyncMock())
    monkeypatch.setattr(
        c, "_request", AsyncMock(side_effect=httpx.ConnectError("connection refused"))
    )
    response = json.loads(
        await server.run_agent(
            "Do nothing", str(tmp_path), agent="mcp-reviewer", wait_s=0
        )
    )
    assert response["ok"] is False
    assert "ConnectError" in response["error"]
    assert profiles.list_uses("reviewer") == []
    assert profiles.delete("reviewer", expected_revision=1, confirm=True)["deleted"]


def test_host_gated_administrative_release_is_audited_and_requires_dead_owner(
    tmp_path: Path,
) -> None:
    """A crashed owner's ambiguous reservation can be freed only by explicit audit."""
    folder = tmp_path / "admin"
    profiles = ProfileStore(folder)
    profiles.create("reviewer", "Review", "No edits")
    script = """
import os,sys
from pathlib import Path
from subcontractor.profile_store import ProfileStore
p=ProfileStore(Path(sys.argv[1]))
r=p.reserve_use('reviewer')
assert r is not None
r.creation_attempted=True
os._exit(0)
"""
    proc = subprocess.run(  # noqa: S603 - constant isolated script
        [sys.executable, "-c", script, str(folder)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    row = profiles.list_uses("reviewer")[0]
    with pytest.raises(ValueError, match="confirmation"):
        profiles.administrative_release(
            row["token"],
            "reviewer",
            "wrong-session",
            "I checked the backend: no native session was created.",
            "Operator",
        )
    with pytest.raises(ValueError, match="20-1000"):
        profiles.administrative_release(
            row["token"], "reviewer", None, "fine", "Operator"
        )
    outcome = profiles.administrative_release(
        row["token"],
        "reviewer",
        None,
        "I verified all native servers have no work for this reservation.",
        "Release operator",
    )
    assert outcome["released"]
    assert outcome["audited"]
    assert profiles.list_uses("reviewer") == []
    audits = profiles.release_audit()
    assert len(audits) == 1
    assert audits[0]["token"] == row["token"]
    assert audits[0]["reviewer"] == "Release operator"
    assert profiles.delete("reviewer", expected_revision=1, confirm=True)["deleted"]


def test_administrative_release_cannot_delete_live_owner_reservation(
    tmp_path: Path,
) -> None:
    """A live process's lease cannot be overridden, even by an administrator."""
    profiles = ProfileStore(tmp_path / "live-owner")
    profiles.create("reviewer", "Review", "No edits")
    lease = profiles.reserve_use("reviewer")
    assert lease is not None
    with pytest.raises(ValueError, match="still exists"):
        profiles.administrative_release(
            lease.token,
            "reviewer",
            None,
            "I independently inspected the backend and it appears idle.",
            "Operator",
        )
    assert profiles.list_uses("reviewer")[0]["token"] == lease.token
    assert profiles.release_audit() == []
    lease.release()


@pytest.mark.asyncio
async def test_administrative_mcp_tool_is_disabled_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No remote override is available without deliberate host opt-in."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    profiles = ProfileStore(tmp_path / "profile")
    monkeypatch.setattr(server, "PROFILE_STORE", profiles)
    monkeypatch.setattr(server, "PROFILE_ADMIN_RELEASE_ENABLED", False)
    response = json.loads(
        await server.administrative_release_profile_use(
            "unknown-token",
            "reviewer",
            "",
            "I have inspected the native backend and verified it is idle.",
            "Operator",
            verified_native_idle=True,
            confirm=True,
        )
    )
    assert response["ok"] is False
    assert "disabled" in response["error"]
    assert json.loads(await server.list_profile_release_audit())["releases"] == []


@pytest.mark.asyncio
async def test_slow_shared_registry_release_does_not_stall_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A second deployment holding flock must not block unrelated MCP calls."""
    import threading  # noqa: PLC0415 - test-only blocking synchronisation

    store = ProfileStore(tmp_path / "contended")
    store.create("reviewer", "Read-only", "Read and report")
    reservation = store.reserve_use("reviewer")
    assert reservation is not None
    reservation.bind("run_slow", "ses_slow")
    owner = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_slow",
        "ses_slow",
        tmp_path,
        "mcp-reviewer",
        phase="completed",
        profile_use=reservation,
    )
    owner._runs[run.run_id] = run
    entered = threading.Event()
    release_lock = threading.Event()
    real_release = reservation.release

    def blocking_release() -> None:
        entered.set()
        assert release_lock.wait(timeout=3)
        real_release()

    monkeypatch.setattr(reservation, "release", blocking_release)
    started = asyncio.get_running_loop().time()
    owner._notify(run)
    async with asyncio.timeout(1):
        while not entered.is_set():  # noqa: ASYNC110 - observing thread-side progress
            await asyncio.sleep(0.01)
    assert asyncio.get_running_loop().time() - started < 0.5
    # An independent coroutine is scheduled while native cleanup waits.
    await asyncio.wait_for(asyncio.sleep(0.01), timeout=0.5)
    assert len(store.list_uses("reviewer")) == 1
    release_lock.set()
    await owner.drain_profile_releases()
    assert store.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_async_profile_bind_allows_unrelated_work_to_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Managed-profile binding runs in the executor, not under the event loop."""
    import threading  # noqa: PLC0415

    store = ProfileStore(tmp_path / "bind")
    store.create("reviewer", "Read-only", "Read and report")
    reservation = store.reserve_use("reviewer")
    assert reservation is not None
    owner = OpenCodeController("opencode", "provider/model")
    run = RunState("run_bind", "ses_bind", tmp_path, "mcp-reviewer")
    entered = threading.Event()
    release_lock = threading.Event()
    real_bind = reservation.bind

    def blocking_bind(run_id: str, session_id: str, state_path: Path | None) -> None:
        entered.set()
        assert release_lock.wait(timeout=3)
        real_bind(run_id, session_id, state_path)

    monkeypatch.setattr(reservation, "bind", blocking_bind)
    task = asyncio.create_task(owner._attach_profile_use(run, reservation))
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():  # noqa: ASYNC110 - observing thread-side progress
                await asyncio.sleep(0.01)
        await asyncio.wait_for(asyncio.sleep(0.01), timeout=0.5)
        assert run.profile_use is None
    finally:
        release_lock.set()
    await task
    assert run.profile_use is reservation
    reservation.release()


@pytest.mark.asyncio
async def test_host_enabled_admin_release_tool_records_durable_audit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MCP administrative path requires operator attestations and survives reopen."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    folder = tmp_path / "admin-mcp"
    store = ProfileStore(folder)
    store.create("reviewer", "Review", "Read")
    script = """
import os,sys
from pathlib import Path
from subcontractor.profile_store import ProfileStore
p=ProfileStore(Path(sys.argv[1]))
r=p.reserve_use('reviewer')
assert r is not None
os._exit(0)
"""
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, str(folder)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    token = store.list_uses("reviewer")[0]["token"]
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server, "PROFILE_ADMIN_RELEASE_ENABLED", True)
    incomplete = json.loads(
        await server.administrative_release_profile_use(
            token,
            "reviewer",
            "",
            "Checked all relevant OpenCode native servers for active work.",
            "Release reviewer",
            verified_native_idle=False,
            confirm=True,
        )
    )
    assert incomplete["ok"] is False
    accepted = json.loads(
        await server.administrative_release_profile_use(
            token,
            "reviewer",
            "",
            "Checked the native API and found no active sessions or descendants.",
            "Release reviewer",
            verified_native_idle=True,
            confirm=True,
        )
    )
    assert accepted["ok"] is True
    assert accepted["released"] is True
    rows = json.loads(await server.list_profile_release_audit())
    assert rows["ok"] is True
    assert rows["releases"][0]["token"] == token
    assert ProfileStore(folder).release_audit()[0]["reviewer"] == "Release reviewer"
    assert store.list_uses("reviewer") == []


def test_release_and_audit_work_even_when_manifests_are_corrupted(
    tmp_path: Path,
) -> None:
    """SQLite-only cleanup must not depend on Markdown recovery succeeding."""
    store = ProfileStore(tmp_path / "corrupt")
    store.create("reviewer", "Review", "Read")
    lease = store.reserve_use("reviewer")
    assert lease is not None
    store.manifest.write_text("{corrupt main")
    store.backup.write_text("{corrupt backup")
    with pytest.raises(RuntimeError, match="manual recovery"):
        store.list()
    lease.release()
    assert store.list_uses("reviewer") == []
    assert store.release_audit() == []
    assert store.reconcile_uses()["unresolved"] == []


def test_profile_lock_contention_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stuck cooperating deployment must not block all profile tools forever."""
    from subcontractor import profile_store as module  # noqa: PLC0415

    store = ProfileStore(tmp_path / "timed-lock")
    store.create("reader", "Read", "Read-only")
    script = """
import fcntl,os,sys
fd=os.open(sys.argv[1],os.O_RDWR)
fcntl.flock(fd,fcntl.LOCK_EX)
print('locked',flush=True)
sys.stdin.readline()
fcntl.flock(fd,fcntl.LOCK_UN)
os.close(fd)
"""
    proc = subprocess.Popen(  # noqa: S603 - fixed interpreter-only test script
        [sys.executable, "-c", script, str(store.lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "locked"
        monkeypatch.setattr(module, "_PROFILE_LOCK_TIMEOUT_S", 0.12)
        with pytest.raises(TimeoutError, match="lock timed out"):
            store.list()
    finally:
        assert proc.stdin is not None
        proc.stdin.write("\n")
        proc.stdin.flush()
        stdout, stderr = proc.communicate(timeout=8)
        assert proc.returncode == 0, (stdout, stderr)
    assert store.list()[0]["name"] == "mcp-reader"


@pytest.mark.asyncio
async def test_cancelled_mcp_call_cannot_abort_unused_reservation_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancellation does not cancel the controller-tracked executor release."""
    import threading  # noqa: PLC0415

    profiles = ProfileStore(tmp_path / "cancelled")
    profiles.create("reviewer", "Review", "No edits")
    lease = profiles.reserve_use("reviewer")
    assert lease is not None
    controller = OpenCodeController("opencode", "provider/model")
    entered = threading.Event()
    proceed = threading.Event()
    original = lease.release

    def blocking_release() -> None:
        entered.set()
        assert proceed.wait(timeout=3)
        original()

    monkeypatch.setattr(lease, "release", blocking_release)
    cleanup = asyncio.create_task(controller.release_unattached_profile(lease))
    try:
        async with asyncio.timeout(2):
            while not entered.is_set():  # noqa: ASYNC110 - observe worker thread
                await asyncio.sleep(0.01)
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup
        assert len(profiles.list_uses("reviewer")) == 1
    finally:
        proceed.set()
    await controller.drain_profile_releases()
    assert profiles.list_uses("reviewer") == []


@pytest.mark.asyncio
async def test_genuine_native_failed_outcome_releases_managed_profile(
    tmp_path: Path,
) -> None:
    """A known failed native turn is terminal, unlike uncertain prompt POST."""
    profiles = ProfileStore(tmp_path / "native-failed")
    profiles.create("reviewer", "Reviewer", "Read-only")
    lease = profiles.reserve_use("reviewer")
    assert lease is not None
    lease.bind("run_failed", "ses_failed")
    owner = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_failed",
        "ses_failed",
        tmp_path,
        "mcp-reviewer",
        phase="failed",
        error="session outcome: failed",
        profile_use=lease,
    )
    owner._runs[run.run_id] = run
    owner._notify(run)
    await owner.drain_profile_releases()
    assert profiles.list_uses("reviewer") == []
    assert profiles.delete("reviewer", expected_revision=1, confirm=True)["deleted"]


def test_terminal_native_failure_recovers_after_crash_before_release(
    tmp_path: Path,
) -> None:
    """Exact saved native-failure evidence can clear a stranded reservation."""
    from subcontractor.state_store import RunStore  # noqa: PLC0415

    profiles = ProfileStore(tmp_path / "failed-recovery")
    profiles.create("reviewer", "Reviewer", "Read-only")
    db = RunStore(tmp_path / "saved" / "runs.sqlite3")
    safe = profiles.reserve_use("reviewer")
    assert safe is not None
    safe.bind("run_native_failed", "ses_native_failed", db.path)
    db.save(
        {
            "run_id": "run_native_failed",
            "session_id": "ses_native_failed",
            "agent": "mcp-reviewer",
            "phase": "failed",
            "error": "session outcome: failed",
            "pending_permissions": {},
        }
    )
    uncertain = profiles.reserve_use("reviewer")
    assert uncertain is not None
    uncertain.bind("run_initial_ambiguous", "ses_initial_ambiguous", db.path)
    db.save(
        {
            "run_id": "run_initial_ambiguous",
            "session_id": "ses_initial_ambiguous",
            "agent": "mcp-reviewer",
            "phase": "failed",
            "error": "initial prompt failed; session may be recoverable",
            "pending_permissions": {},
        }
    )
    result = ProfileStore(profiles.agent_dir).reconcile_uses("reviewer")
    assert result["cleared"] == [safe.token]
    assert [row["token"] for row in result["unresolved"]] == [uncertain.token]
