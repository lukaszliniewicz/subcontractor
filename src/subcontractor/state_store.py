"""SQLite-backed run metadata, isolated per MCP deployment."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import stat
import threading
from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from pathlib import Path


# POSIX advisory byte-range locks are process-scoped. Reuse one open lock
# descriptor per (PID, database) so tests may deliberately reconstruct two
# controller instances without releasing the process's exclusive ownership.
_OWNED_LOCKS: dict[tuple[int, str], int] = {}
_LOCKS_MUTEX = threading.Lock()
_PRUNABLE_PHASES = ("completed", "failed", "cancelled", "interrupted")


def _sqlite_utc_cutoff(timestamp: float) -> str:
    """Render SQLite's UTC timestamp format without local timezone ambiguity."""
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


class StateInUseError(RuntimeError):
    """Another process already writes to this run-state database."""


def _check_private_lockfile(fd: int, lock_path: Path) -> None:
    """Reject symlinks and permissive lockfile modes without chmod side effects."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        message = f"run-state lockfile must be private (0600): {lock_path}"
        raise PermissionError(message)


def _own_state_database(path: Path) -> None:
    """Reject a second MCP process attempting to write the same SQLite store."""
    key = (os.getpid(), str(path))
    with _LOCKS_MUTEX:
        if key in _OWNED_LOCKS:
            return
        lock_path = path.with_name(f"{path.name}.lock")
        flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open(lock_path, flags, 0o600)
        try:
            _check_private_lockfile(fd, lock_path)
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                message = (
                    "another Subcontractor service already uses the run-state "
                    f"database {path}. Connect this client to that service over "
                    "HTTP (http://127.0.0.1:8090/mcp unless it was given another "
                    "port), or give this one a database of its own with "
                    "OPENCODE_SUBAGENTS_STATE_PATH"
                )
                raise StateInUseError(message) from exc
            _OWNED_LOCKS[key] = fd  # Keep lock held for this process lifetime.
        except BaseException:
            os.close(fd)
            raise


class RunStore:
    """Persist resumable run snapshots without storing OpenCode credentials."""

    def __init__(self, path: Path) -> None:
        """Initialize a private SQLite store and its schema."""
        self.path = path.expanduser().resolve()
        try:
            self.path.parent.mkdir(parents=True, mode=0o700)
        except FileExistsError as exc:
            if not self.path.parent.is_dir():
                raise NotADirectoryError(str(self.path.parent)) from exc
        else:
            self.path.parent.chmod(0o700)
        if stat.S_IMODE(self.path.parent.stat().st_mode) & 0o077:
            message = f"run-state directory must be private (0700): {self.path.parent}"
            raise PermissionError(message)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if (
                not self.path.is_file()
                or stat.S_IMODE(self.path.stat().st_mode) & 0o077
            ):
                message = f"run-state database must be private (0600): {self.path}"
                raise PermissionError(message) from None
        else:
            os.close(fd)
        _own_state_database(self.path)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS runs ("
                "run_id TEXT PRIMARY KEY, payload TEXT NOT NULL, "
                "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS settings ("
                "key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            # Token and cost totals per model and minute (see ``usage``).
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage_minute ("
                "model TEXT NOT NULL, minute INTEGER NOT NULL, "
                "input INTEGER NOT NULL DEFAULT 0, "
                "output INTEGER NOT NULL DEFAULT 0, "
                "reasoning INTEGER NOT NULL DEFAULT 0, "
                "cache_read INTEGER NOT NULL DEFAULT 0, "
                "cache_write INTEGER NOT NULL DEFAULT 0, "
                "cost REAL NOT NULL DEFAULT 0, "
                "priced INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (model, minute))"
            )

    def _connect(self) -> sqlite3.Connection:
        """Open a transaction-capable connection with a short lock timeout."""
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def get_setting(self, key: str) -> dict[str, Any] | None:
        """Read one private setting; reject malformed security policy records."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT payload FROM settings WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        try:
            payload: object = json.loads(str(row[0]))
        except (TypeError, ValueError) as exc:
            message = f"invalid JSON in setting {key!r}"
            raise ValueError(message) from exc
        if not isinstance(payload, dict):
            message = f"setting {key!r} must contain a JSON object"
            raise TypeError(message)
        return cast("dict[str, Any]", payload)

    def set_setting(self, key: str, payload: dict[str, Any]) -> None:
        """Write one configuration snapshot atomically."""
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO settings(key, payload) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET payload = excluded.payload",
                (key, encoded),
            )

    def add_usage(self, model: str, minute: int, values: tuple[float, ...]) -> None:
        """Add token and cost amounts to one model's total for one minute.

        ``values`` are input, output, reasoning, cache read, cache write,
        cost and priced tokens, in that order.
        """
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO usage_minute(model, minute, input, output, reasoning, "
                "cache_read, cache_write, cost, priced) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(model, minute) DO UPDATE SET "
                "input = input + excluded.input, output = output + excluded.output, "
                "reasoning = reasoning + excluded.reasoning, "
                "cache_read = cache_read + excluded.cache_read, "
                "cache_write = cache_write + excluded.cache_write, "
                "cost = cost + excluded.cost, priced = priced + excluded.priced",
                (
                    model,
                    minute,
                    *(int(v) for v in values[:5]),
                    values[5],
                    int(values[6]),
                ),
            )

    def load_usage(self, since_minute: int) -> list[tuple[Any, ...]]:
        """Return (model, minute, input, ..., cost, priced) rows from a minute on."""
        with closing(self._connect()) as db:
            return cast(
                "list[tuple[Any, ...]]",
                db.execute(
                    "SELECT model, minute, input, output, reasoning, cache_read, "
                    "cache_write, cost, priced FROM usage_minute WHERE minute >= ?",
                    (since_minute,),
                ).fetchall(),
            )

    def prune_usage(self, before_minute: int) -> None:
        """Forget usage totals older than a minute."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM usage_minute WHERE minute < ?", (before_minute,))

    def save(
        self, payload: dict[str, Any], *, preserve_updated_at: bool = False
    ) -> None:
        """Save a snapshot, optionally preserving age for retention metadata."""
        encoded = json.dumps(payload, ensure_ascii=False)
        with closing(self._connect()) as db, db:
            if preserve_updated_at:
                # New descendant IDs found during retirement are lineage
                # metadata, not a new user operation; keep the expiry window.
                result = db.execute(
                    "UPDATE runs SET payload = ? WHERE run_id = ?",
                    (encoded, payload["run_id"]),
                )
                if result.rowcount != 1:
                    message = "cannot preserve retention age of a missing run"
                    raise ValueError(message)
            else:
                db.execute(
                    "INSERT INTO runs(run_id, payload) VALUES (?, ?) "
                    "ON CONFLICT(run_id) DO UPDATE SET "
                    "payload=excluded.payload, updated_at=CURRENT_TIMESTAMP",
                    (payload["run_id"], encoded),
                )

    def expired_run_ids(
        self,
        cutoff_timestamp: float,
        *,
        limit: int = 20,
        offset: int = 0,
        database: tuple[str, set[str]] | None = None,
    ) -> list[str]:
        """Find old inactive rows; never select live or unconfirmed phases.

        ``database`` limits them to runs in certain session databases: the one
        that rows naming none are in, and those wanted.
        """
        cutoff = _sqlite_utc_cutoff(cutoff_timestamp)
        unnamed, wanted = database or ("", set[str]())
        with closing(self._connect()) as db:
            rows = cast(
                "list[tuple[str]]",
                db.execute(
                    "SELECT run_id FROM runs WHERE updated_at < ? AND "
                    "(CASE WHEN json_valid(payload) THEN "
                    "json_extract(payload, '$.phase') END) IN (?, ?, ?, ?) "
                    "AND (? OR (CASE WHEN json_valid(payload) THEN "
                    "coalesce(json_extract(payload, '$.database'), ?) END) IN "
                    "(SELECT value FROM json_each(?))) "
                    "ORDER BY updated_at ASC, run_id ASC LIMIT ? OFFSET ?",
                    (
                        cutoff,
                        *_PRUNABLE_PHASES,
                        database is None,
                        unnamed,
                        json.dumps(sorted(wanted)),
                        limit,
                        offset,
                    ),
                ).fetchall(),
            )
        return [run_id for (run_id,) in rows]

    def delete_expired_run(self, run_id: str, cutoff_timestamp: float) -> bool:
        """Atomically recheck last modification and phase before deletion."""
        cutoff = _sqlite_utc_cutoff(cutoff_timestamp)
        with closing(self._connect()) as db, db:
            result = db.execute(
                "DELETE FROM runs WHERE run_id = ? AND updated_at < ? AND "
                "(CASE WHEN json_valid(payload) THEN "
                "json_extract(payload, '$.phase') END) IN (?, ?, ?, ?)",
                (run_id, cutoff, *_PRUNABLE_PHASES),
            )
            return result.rowcount == 1

    def delete_run(self, run_id: str) -> bool:
        """Delete one stopped run on request, whatever its age."""
        with closing(self._connect()) as db, db:
            result = db.execute(
                "DELETE FROM runs WHERE run_id = ? AND "
                "(CASE WHEN json_valid(payload) THEN "
                "json_extract(payload, '$.phase') END) IN (?, ?, ?, ?)",
                (run_id, *_PRUNABLE_PHASES),
            )
            return result.rowcount == 1

    def load_all(self) -> list[dict[str, Any]]:
        """Return previously saved runs in newest-first update order."""
        with closing(self._connect()) as db:
            rows = cast(
                "list[tuple[str]]",
                db.execute(
                    "SELECT payload FROM runs ORDER BY updated_at DESC"
                ).fetchall(),
            )
        runs: list[dict[str, Any]] = []
        for (raw,) in rows:
            try:
                payload: object = json.loads(raw)
            except (TypeError, ValueError):
                logging.getLogger(__name__).warning(
                    "Ignoring invalid JSON in saved run"
                )
                continue
            if isinstance(payload, dict):
                runs.append(cast("dict[str, Any]", payload))
            else:
                logging.getLogger(__name__).warning("Ignoring non-object saved run")
        return runs
