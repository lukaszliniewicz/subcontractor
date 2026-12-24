# pyright: reportPrivateUsage=false
"""Crash consistency of managed profile files and their durable manifest."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from pathlib import Path


_CRASH_SCRIPT = """
import os
import signal
import sys
from pathlib import Path
from subcontractor.profile_store import ProfileStore

folder = Path(sys.argv[1])
operation = sys.argv[2]
stage = sys.argv[3]
store = ProfileStore(folder)

def abrupt_shutdown(where):
    if where == stage:
        os.kill(os.getpid(), signal.SIGKILL)

store._checkpoint = abrupt_shutdown
if operation == "create":
    store.create("survivor", "Crash test", "Instructions are durable")
elif operation == "update":
    store.update("survivor", expected_revision=1, description="Updated")
elif operation == "delete":
    store.delete("survivor", expected_revision=1, confirm=True)
else:
    raise AssertionError(operation)
raise AssertionError("failure injection was not reached")
"""


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
@pytest.mark.parametrize(
    "stage",
    ["after_journal", "after_file", "after_manifest", "after_backup"],
)
def test_sigkill_at_every_profile_transaction_stage_recovers(
    tmp_path: Path, operation: str, stage: str
) -> None:
    """Reopening the store always completes one valid, durable transaction."""
    folder = tmp_path / f"{operation}-{stage}"
    store = ProfileStore(folder)
    if operation != "create":
        store.create("survivor", "Crash test", "Instructions are durable")
    result = subprocess.run(  # noqa: S603 - isolated interpreter with constant script
        [sys.executable, "-c", _CRASH_SCRIPT, str(folder), operation, stage],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == -9, result.stderr
    assert (folder / ".subagents-managed-profiles.pending.json").exists()

    recovered = ProfileStore(folder)
    profiles = recovered.list()
    assert not recovered.journal.exists()
    assert recovered.backup.exists()
    assert recovered.manifest.read_bytes() == recovered.backup.read_bytes()

    if operation == "delete":
        assert profiles == []
        assert not (folder / "mcp-survivor.md").exists()
    else:
        assert len(profiles) == 1
        profile = recovered.get("survivor")
        assert profile["revision"] == (2 if operation == "update" else 1)
        assert profile["description"] == (
            "Updated" if operation == "update" else "Crash test"
        )
        assert (folder / "mcp-survivor.md").is_file()
    assert recovered.list() == profiles


def test_corrupted_manifest_uses_verified_committed_mirror(tmp_path: Path) -> None:
    """Recover corrupted JSON only from a valid, last-committed backup."""
    store = ProfileStore(tmp_path / "mirror")
    store.create("recoverable", "Mirror test", "Safe instructions")
    assert store.manifest.read_bytes() == store.backup.read_bytes()
    store.manifest.write_text("{corrupt JSON")
    restored = ProfileStore(store.agent_dir)
    assert restored.get("recoverable")["revision"] == 1
    assert restored.manifest.read_bytes() == restored.backup.read_bytes()
    assert (store.agent_dir / "mcp-recoverable.md").is_file()


def test_corrupted_both_manifests_fails_closed(tmp_path: Path) -> None:
    """Never silently discard ownership when both copies are damaged."""
    store = ProfileStore(tmp_path / "damaged")
    store.create("protected", "Protected", "Do not overwrite")
    store.manifest.write_text("{corrupt")
    store.backup.write_text("{also corrupt")
    with pytest.raises(RuntimeError, match="manual recovery"):
        store.list()
    with pytest.raises(RuntimeError, match="manual recovery"):
        store.create("another", "No", "Still no")
    assert (store.agent_dir / "mcp-protected.md").exists()


def test_external_edit_during_interrupted_transaction_blocks_replay(
    tmp_path: Path,
) -> None:
    """Do not overwrite third-party edits just because a journal exists."""
    folder = tmp_path / "third-party"
    store = ProfileStore(folder)
    store.create("survivor", "Old", "Original")
    result = subprocess.run(  # noqa: S603 - isolated interpreter with constant script
        [sys.executable, "-c", _CRASH_SCRIPT, str(folder), "update", "after_journal"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == -9
    target = folder / "mcp-survivor.md"
    target.write_text("External changes: do not overwrite me")
    with pytest.raises(RuntimeError, match="manual recovery"):
        ProfileStore(folder).list()
    assert target.read_text() == "External changes: do not overwrite me"
    assert store.journal.exists()


def test_corrupt_journal_never_executes_or_discards_unknown_data(
    tmp_path: Path,
) -> None:
    """A malformed pending record freezes changes for manual inspection."""
    store = ProfileStore(tmp_path / "journal")
    store.create("safe", "Safe", "Untouched")
    path = store.agent_dir / "mcp-safe.md"
    original = path.read_bytes()
    store.journal.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "mcp-../../escape",
                "before": None,
                "after": None,
            }
        )
    )
    store.journal.chmod(0o600)
    with pytest.raises(ValueError, match="profile name"):
        store.list()
    assert path.read_bytes() == original


def test_large_multibyte_profile_journal_recovers_after_sigkill(tmp_path: Path) -> None:
    """Valid multi-byte input must never produce an undecodable journal."""
    folder = tmp_path / "multibyte"
    old_body = "字" * 35_000
    store = ProfileStore(folder)
    store.create("multilingual", "Unicode profile", old_body)
    script = """
import os, signal, sys
from pathlib import Path
from subcontractor.profile_store import ProfileStore
store = ProfileStore(Path(sys.argv[1]))
def kill(stage):
    if stage == 'after_journal':
        os.kill(os.getpid(), signal.SIGKILL)
store._checkpoint = kill
store.update(
    'multilingual', expected_revision=1,
    instructions='語' * 35_000,
)
"""
    process = subprocess.run(  # noqa: S603 - constant isolated test script
        [sys.executable, "-c", script, str(folder)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert process.returncode == -9, process.stderr
    assert ProfileStore(folder).get("multilingual")["revision"] == 2
    assert (folder / "mcp-multilingual.md").read_text().count("語") == 35_000
    assert not store.journal.exists()


def test_stale_or_corrupted_backup_is_rebuilt_from_valid_manifest(
    tmp_path: Path,
) -> None:
    """A backup must match the latest committed profile state after recovery."""
    store = ProfileStore(tmp_path / "stale-backup")
    store.create("survivor", "Original", "Read")
    old_backup = store.backup.read_bytes()
    store.update("survivor", expected_revision=1, description="New description")
    store.backup.write_bytes(old_backup)
    recovered = ProfileStore(store.agent_dir)
    assert recovered.get("survivor")["revision"] == 2
    assert recovered.manifest.read_bytes() == recovered.backup.read_bytes()
    store.backup.write_text("{broken")
    assert recovered.list()[0]["healthy"] is True
    assert recovered.backup.read_bytes() == recovered.manifest.read_bytes()


def test_future_manifest_is_not_downgraded_to_old_backup(tmp_path: Path) -> None:
    """A newer manifest schema is an intentional boundary, not corruption."""
    store = ProfileStore(tmp_path / "future")
    store.create("survivor", "Current", "Read")
    main = json.loads(store.manifest.read_text())
    main["schema_version"] = 999
    store.manifest.write_text(json.dumps(main))
    with pytest.raises(ValueError, match="schema downgrade"):
        ProfileStore(store.agent_dir).list()
    assert json.loads(store.manifest.read_text())["schema_version"] == 999


def test_damaged_manifest_is_preserved_for_diagnostics(tmp_path: Path) -> None:
    """Recovery creates a private forensic copy rather than discarding evidence."""
    store = ProfileStore(tmp_path / "forensic")
    store.create("survivor", "Current", "Read")
    store.manifest.write_text("{broken original")
    copy = ProfileStore(store.agent_dir)
    assert copy.list()[0]["healthy"] is True
    records = list(store.agent_dir.glob(".subagents-managed-profiles.corrupt-*.json"))
    assert len(records) == 1
    assert records[0].read_text() == "{broken original"
    assert records[0].stat().st_mode & 0o077 == 0


def test_private_orphan_temp_files_are_cleaned_under_lock(tmp_path: Path) -> None:
    """Crash remnants cannot pile up indefinitely or touch normal files."""
    store = ProfileStore(tmp_path / "tmp")
    store.create("survivor", "Current", "Read")
    orphan = store.agent_dir / ".subagents-new-crash-remnant"
    orphan.write_bytes(b"unfinished temporary content")
    orphan.chmod(0o600)
    unrelated = store.agent_dir / "unrelated-file.md"
    unrelated.write_text("untouched")
    assert store.list()[0]["healthy"] is True
    assert not orphan.exists()
    assert unrelated.read_text() == "untouched"


def test_future_backup_is_not_rewritten_with_older_schema(tmp_path: Path) -> None:
    """An unexpected newer mirror remains available for manual migration."""
    store = ProfileStore(tmp_path / "future-backup")
    store.create("survivor", "Current", "Read")
    backup = json.loads(store.backup.read_text())
    backup["schema_version"] = 999
    store.backup.write_text(json.dumps(backup))
    with pytest.raises(ValueError, match="schema downgrade"):
        ProfileStore(store.agent_dir).list()
    assert json.loads(store.backup.read_text())["schema_version"] == 999
