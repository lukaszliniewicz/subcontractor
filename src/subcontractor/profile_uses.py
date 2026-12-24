"""Shared durable admission registry for MCP-managed OpenCode profile use."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from subcontractor.profile_store import ProfileStore

_MIN_RELEASE_REASON = 20
_MAX_RELEASE_REASON = 1000
_MAX_REVIEWER_NAME = 120
_MAX_RELEASE_AUDIT = 100


@dataclass
class ProfileUse:
    """A durable reservation kept until the associated root run is terminal."""

    store: ProfileStore
    name: str
    token: str
    read_only: bool = False
    creation_attempted: bool = False
    attached: bool = False
    released: bool = False

    def bind(
        self, run_id: str, session_id: str, state_path: Path | None = None
    ) -> None:
        """Persist native session and durable run-state location for recovery."""
        self.store.bind_use(self.token, run_id, session_id, state_path)
        self.attached = True

    def release(self) -> None:
        """Remove a reservation only after a known-safe terminal transition."""
        if not self.released:
            self.store.release_use(self.token)
            self.released = True


class UseRegistry:
    """SQLite registry protected by the owning ProfileStore's global flock."""

    def __init__(self, path: Path) -> None:
        """Prepare one shared private database without accepting symlinks."""
        self.path = path
        if path.is_symlink():
            message = "profile-use registry cannot be a symlink"
            raise ValueError(message)
        try:
            fd = os.open(
                path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
        except FileExistsError:
            if (
                not path.is_file()
                or path.stat().st_uid != os.geteuid()
                or stat.S_IMODE(path.stat().st_mode) & 0o077
            ):
                message = "profile-use registry must be a private owned regular file"
                raise PermissionError(message) from None
        else:
            os.close(fd)
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS profile_uses ("
                "token TEXT PRIMARY KEY, profile TEXT NOT NULL, "
                "run_id TEXT, session_id TEXT, state_path TEXT, pid INTEGER NOT NULL, "
                "created_at REAL NOT NULL)"
            )
            columns = {
                str(item[1])
                for item in db.execute("PRAGMA table_info(profile_uses)").fetchall()
            }
            if "state_path" not in columns:
                db.execute("ALTER TABLE profile_uses ADD COLUMN state_path TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS profile_uses_profile "
                "ON profile_uses(profile)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS profile_use_release_audit ("
                "audit_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "token TEXT NOT NULL, profile TEXT NOT NULL, "
                "run_id TEXT, session_id TEXT, state_path TEXT, "
                "reason TEXT NOT NULL, reviewer TEXT NOT NULL, "
                "released_at REAL NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def reserve(self, name: str) -> str:
        """Create an on-disk lease before a native session can be launched."""
        token = uuid.uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO profile_uses(token,profile,pid,created_at) "
                "VALUES(?,?,?,?)",
                (token, name, os.getpid(), time.time()),
            )
        return token

    def bind(
        self, token: str, run_id: str, session_id: str, state_path: Path | None
    ) -> None:
        """Make an admission record traceable after a controller restart."""
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE profile_uses SET run_id=?,session_id=?,state_path=? "
                "WHERE token=? AND run_id IS NULL AND session_id IS NULL",
                (run_id, session_id, str(state_path) if state_path else None, token),
            )
            if cursor.rowcount != 1:
                message = "profile-use reservation was lost or already bound"
                raise RuntimeError(message)

    def release(self, token: str) -> None:
        """Delete only an exact token, not another worker's reservation."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM profile_uses WHERE token=?", (token,))

    @staticmethod
    def _process_exists(pid: int) -> bool:
        """Treat any unexpected PID-inspection error as a live owner."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return True
        return True

    def administrative_release(
        self,
        token: str,
        profile: str,
        session_id: str | None,
        reason: str,
        reviewer: str,
    ) -> dict[str, Any]:
        """Audited manual override, never silently unblocking live owners."""
        if (
            len(reason.strip()) < _MIN_RELEASE_REASON
            or len(reason) > _MAX_RELEASE_REASON
        ):
            message = (
                "administrative release requires a concrete 20-1000 character reason"
            )
            raise ValueError(message)
        if not reviewer.strip() or len(reviewer) > _MAX_REVIEWER_NAME:
            message = "administrative release requires a named reviewer"
            raise ValueError(message)
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT token,profile,run_id,session_id,state_path,pid "
                "FROM profile_uses WHERE token=?",
                (token,),
            ).fetchone()
            if row is None:
                message = "unknown profile-use token"
                raise ValueError(message)
            _, saved_profile, run_id, saved_session, state_path, pid = row
            if saved_profile != profile or saved_session != session_id:
                message = (
                    "profile/session confirmation differs from the saved reservation"
                )
                raise ValueError(message)
            if self._process_exists(int(pid)):
                message = (
                    "original MCP process still exists; refusing administrative release"
                )
                raise ValueError(message)
            db.execute(
                "INSERT INTO profile_use_release_audit "
                "(token,profile,run_id,session_id,state_path,"
                "reason,reviewer,released_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    token,
                    profile,
                    run_id,
                    saved_session,
                    state_path,
                    reason.strip(),
                    reviewer.strip(),
                    time.time(),
                ),
            )
            cursor = db.execute(
                "DELETE FROM profile_uses WHERE token=? AND profile=?",
                (token, profile),
            )
            if cursor.rowcount != 1:
                message = "profile-use token changed during release"
                raise RuntimeError(message)
        return {
            "token": token,
            "profile": profile,
            "session_id": saved_session,
            "released": True,
            "audited": True,
        }

    def audit(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return a bounded history of explicit administrative releases."""
        if not 1 <= limit <= _MAX_RELEASE_AUDIT:
            message = "audit limit must be between 1 and 100"
            raise ValueError(message)
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT token,profile,run_id,session_id,reason,reviewer,released_at "
                "FROM profile_use_release_audit "
                "ORDER BY audit_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "token": str(token),
                "profile": str(profile),
                "run_id": str(run_id) if run_id is not None else None,
                "session_id": str(sid) if sid is not None else None,
                "reason": str(reason),
                "reviewer": str(reviewer),
                "released_at": float(timestamp),
            }
            for token, profile, run_id, sid, reason, reviewer, timestamp in rows
        ]

    def list(self, name: str | None = None) -> list[dict[str, Any]]:
        """Expose all unresolved use records for safe diagnosis."""
        with closing(self._connect()) as db:
            if name is None:
                rows = db.execute(
                    "SELECT token,profile,run_id,session_id,state_path,pid,created_at "
                    "FROM profile_uses ORDER BY created_at"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT token,profile,run_id,session_id,state_path,pid,created_at "
                    "FROM profile_uses WHERE profile=? ORDER BY created_at",
                    (name,),
                ).fetchall()
        return [
            {
                "token": str(token),
                "profile": str(profile),
                "run_id": str(run_id) if run_id is not None else None,
                "session_id": str(session_id) if session_id is not None else None,
                "state_path": str(state_path) if state_path is not None else None,
                "pid": cast("int", pid),
                "created_at": cast("float", created_at),
            }
            for token, profile, run_id, session_id, state_path, pid, created_at in rows
        ]

    def count(self, name: str) -> int:
        """Count unresolved active or uncertain reservations."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT count(*) FROM profile_uses WHERE profile=?", (name,)
            ).fetchone()
        return int(row[0]) if row else 0

    def confirmed_terminal(self, entry: dict[str, Any]) -> bool:
        """Trust only an exact, durable completed/cancelled run snapshot."""
        run_id = entry.get("run_id")
        session_id = entry.get("session_id")
        state_path = entry.get("state_path")
        profile = entry.get("profile")
        if not all(
            isinstance(item, str) and item
            for item in (run_id, session_id, state_path, profile)
        ):
            return False
        source = Path(cast("str", state_path))
        if not source.is_absolute() or source.is_symlink() or not source.is_file():
            return False
        try:
            with closing(
                sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=2)
            ) as db:
                row = db.execute(
                    "SELECT payload FROM runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
            if row is None:
                return False
            payload: object = json.loads(str(row[0]))
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return False
        if not isinstance(payload, dict):
            return False
        saved = cast("dict[str, Any]", payload)
        return (
            saved.get("run_id") == run_id
            and saved.get("session_id") == session_id
            and saved.get("agent") == profile
            and (
                saved.get("phase") in {"completed", "cancelled"}
                or (
                    saved.get("phase") == "failed"
                    and (
                        saved.get("error") == "session outcome: failed"
                        # The session never received its task (controller's
                        # _PROMPT_NOT_ADMITTED). Legacy "initial prompt
                        # failed;" rows were ambiguous and stay unresolved.
                        or str(saved.get("error")).startswith(
                            "initial prompt not admitted;"
                        )
                    )
                )
            )
            and not saved.get("pending_permissions")
        )
