"""Conservative, cross-process management of MCP-owned OpenCode agent profiles."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from subcontractor.profile_rules import normalise_mcp, permission_rules
from subcontractor.profile_uses import ProfileUse, UseRegistry

if TYPE_CHECKING:
    from collections.abc import Generator

_MANAGED_NAME = re.compile(r"mcp-[a-z][a-z0-9-]{1,49}")
_MAX_INSTRUCTIONS = 40_000
_MAX_DESCRIPTION = 1_000
_MIN_STEPS = 1
_MAX_STEPS = 500
_MAX_MANAGED_PROFILES = 100
_PROFILE_LOCK_TIMEOUT_S = 6.0
_PROFILE_LOCK_RETRY_S = 0.03
_RECENT_USE_S = 600.0
_SHA256_HEX_LENGTH = 64
_MAX_PROFILE_BYTES = 4 * (_MAX_INSTRUCTIONS + _MAX_DESCRIPTION) + 8192
_MAX_JOURNAL_ENCODED_BYTES = 4 * ((_MAX_PROFILE_BYTES + 2) // 3)


def _safe_name(name: str) -> str:
    """Require an explicit MCP ownership prefix and restrict path characters."""
    candidate = name if name.startswith("mcp-") else f"mcp-{name}"
    if _MANAGED_NAME.fullmatch(candidate) is None:
        message = "profile name must be mcp-<lowercase-hyphenated-slug>"
        raise ValueError(message)
    return candidate


def _checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _profile_document(  # noqa: PLR0913 - explicit profile fields
    description: str,
    instructions: str,
    *,
    model: str | None,
    read_only: bool,
    steps: int,
    mcp: list[str] | None,
) -> bytes:
    """Render plain Markdown with JSON-escaped YAML scalar metadata."""
    if not description.strip() or len(description) > _MAX_DESCRIPTION:
        message = "description must contain 1-1000 characters"
        raise ValueError(message)
    if not instructions.strip() or len(instructions) > _MAX_INSTRUCTIONS:
        message = "instructions must contain 1-40000 characters"
        raise ValueError(message)
    if "\x00" in instructions or "\x00" in description:
        message = "profile content cannot contain NUL characters"
        raise ValueError(message)
    if type(read_only) is not bool:
        message = "read_only must be a boolean"
        raise TypeError(message)
    if type(steps) is not int or not _MIN_STEPS <= steps <= _MAX_STEPS:
        message = "steps must be an integer between 1 and 500"
        raise ValueError(message)
    frontmatter = [
        "---",
        f"description: {json.dumps(description.strip(), ensure_ascii=False)}",
        "mode: primary",
        f"steps: {steps}",
    ]
    if model is not None:
        from subcontractor.model_policy import validate_model  # noqa: PLC0415

        frontmatter.append(f"model: {json.dumps(validate_model(model))}")
    rules = permission_rules(read_only=read_only, mcp=mcp)
    if rules:
        frontmatter.append("permissions:")
    for rule in rules:
        frontmatter += [
            f"  - action: {json.dumps(rule.action)}",
            f"    resource: {json.dumps(rule.resource)}",
            f"    effect: {rule.effect}",
        ]
    frontmatter.extend(["---", instructions.strip(), ""])
    result = "\n".join(frontmatter).encode("utf-8")
    if len(result) > _MAX_PROFILE_BYTES:
        message = "rendered profile exceeds the maximum UTF-8 byte length"
        raise ValueError(message)
    return result


def _render(record: dict[str, Any]) -> bytes:
    """Render the file that belongs to a manifest record."""
    return _profile_document(
        record["description"],
        record["instructions"],
        model=record["model"],
        read_only=record["read_only"],
        steps=record["steps"],
        mcp=record.get("mcp"),
    )


def _valid_mcp(record: dict[str, Any]) -> bool:
    """Whether a record's MCP access is one this version could have written."""
    mcp: object = record.get("mcp")
    try:
        return mcp == normalise_mcp(mcp, read_only=record["read_only"])
    except ValueError:
        return False


def _atomic_bytes(destination: Path, content: bytes) -> None:
    """Write a private file using atomic rename and durable directory sync."""
    fd, raw_path = tempfile.mkstemp(prefix=".subagents-new-", dir=destination.parent)
    temp = Path(raw_path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(destination)
        dirfd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        temp.unlink(missing_ok=True)


def _sync_directory(directory: Path) -> None:
    """Make file creation, rename and deletion durable on POSIX."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _unlink_durable(path: Path) -> None:
    """Remove a regular private file, durably, without following symlinks."""
    _check_private_file(path)
    path.unlink()
    _sync_directory(path.parent)


def _exclusive_create(path: Path, content: bytes) -> None:
    """Create a new regular file, refusing to replace any existing entry."""
    fd = os.open(
        path,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    with os.fdopen(fd, "wb") as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    _sync_directory(path.parent)


class UnsupportedManifestVersionError(ValueError):
    """Prevent restoring an older manifest over a future schema."""


def _check_private_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        message = f"unsafe managed profile path: {path.name}"
        raise ValueError(message)
    metadata = path.stat()
    if metadata.st_uid != os.geteuid():
        message = f"managed file must be owned by the MCP process: {path.name}"
        raise PermissionError(message)
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        message = f"managed file must not be accessible to other users: {path.name}"
        raise PermissionError(message)


class ProfileStore:
    """Own only mcp-* Markdown profiles recorded in a shared local manifest."""

    def __init__(self, agent_directory: Path) -> None:
        """Keep OpenCode's existing unmanaged profiles completely untouched."""
        if agent_directory.is_symlink():
            message = "profile directory cannot be a symlink"
            raise ValueError(message)
        agent_directory.mkdir(parents=True, exist_ok=True)
        self.agent_dir = agent_directory.resolve()
        metadata = self.agent_dir.stat()
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o022:
            message = (
                "agent-profile directory must be owned by the MCP user "
                "and not writable by other users"
            )
            raise PermissionError(message)
        self.manifest = self.agent_dir / ".subagents-managed-profiles.json"
        self.backup = self.agent_dir / ".subagents-managed-profiles.backup.json"
        self.journal = self.agent_dir / ".subagents-managed-profiles.pending.json"
        self.lock_path = self.agent_dir / ".subagents-managed-profiles.lock"
        self.uses_path = self.agent_dir / ".subagents-profile-uses.sqlite3"
        self._use_registry: UseRegistry | None = None

    @contextmanager
    def _locked(self, *, recover: bool = True) -> Generator[None]:
        """Serialise work, optionally replaying pending file mutations."""
        fd = os.open(
            self.lock_path,
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
                message = "managed-profile lock must have 0600 permissions"
                raise PermissionError(message)
            deadline = time.monotonic() + _PROFILE_LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        message = "shared profile registry lock timed out"
                        raise TimeoutError(message) from None
                    time.sleep(min(_PROFILE_LOCK_RETRY_S, remaining))
            if recover:
                self._recover_pending()
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read_file(self, path: Path) -> dict[str, dict[str, Any]]:
        _check_private_file(path)
        data: object = json.loads(path.read_text())
        if not isinstance(data, dict):
            message = "managed-profile manifest is not an object"
            raise TypeError(message)
        obj = cast("dict[str, Any]", data)
        if obj.get("schema_version") != 1:
            message = (
                "unknown managed-profile manifest version; refusing schema downgrade"
            )
            raise UnsupportedManifestVersionError(message)
        if not isinstance(obj.get("profiles"), dict):
            message = "malformed managed-profile manifest"
            raise TypeError(message)
        records = cast("dict[str, Any]", obj["profiles"])
        result: dict[str, dict[str, Any]] = {}
        for name, record in records.items():
            if not isinstance(record, dict) or _safe_name(name) != name:
                message = "corrupt managed-profile metadata"
                raise ValueError(message)
            entry = cast("dict[str, Any]", record)
            if (
                type(entry.get("revision")) is not int
                or entry["revision"] < 1
                or not isinstance(entry.get("sha256"), str)
                or len(entry["sha256"]) != _SHA256_HEX_LENGTH
                or not isinstance(entry.get("description"), str)
                or not isinstance(entry.get("instructions"), str)
                or not isinstance(entry.get("read_only"), bool)
                or type(entry.get("steps")) is not int
                or (
                    entry.get("model") is not None
                    and not isinstance(entry.get("model"), str)
                )
                or not _valid_mcp(entry)
            ):
                message = f"corrupt profile manifest entry for {name}"
                raise ValueError(message)
            result[name] = entry
        return result

    def _read(self) -> dict[str, dict[str, Any]]:  # noqa: C901 - recovery paths
        """Read a validated manifest; repair only recoverable mirror damage."""
        if self.manifest.is_symlink() or self.backup.is_symlink():
            message = "unsafe managed-profile manifest or mirror symlink"
            raise ValueError(message)
        if not self.manifest.exists() and not self.backup.exists():
            return {}
        try:
            current = self._read_file(self.manifest)
        except UnsupportedManifestVersionError:
            # A future version may have intentionally migrated the schema.
            raise
        except (OSError, ValueError, TypeError) as exc:
            try:
                recovered = self._read_file(self.backup)
            except (OSError, ValueError, TypeError):
                message = (
                    "managed-profile manifest is damaged and has no valid backup; "
                    "manual recovery required, refusing changes"
                )
                raise RuntimeError(message) from exc
            if self.manifest.exists():
                _check_private_file(self.manifest)
                # Preserve evidence rather than replacing the only damaged
                # copy in place without an operator-visible trace.
                forensic = self.agent_dir / (
                    f".subagents-managed-profiles.corrupt-{uuid.uuid4().hex}.json"
                )
                _exclusive_create(forensic, self.manifest.read_bytes())
            _atomic_bytes(self.manifest, self._serialize(recovered))
            logging.getLogger(__name__).warning(
                "Restored damaged managed-profile manifest from its mirror"
            )
            return recovered
        if not self.journal.exists():
            try:
                mirror = self._read_file(self.backup)
            except UnsupportedManifestVersionError:
                # An unrecognised newer backup might be the last known valid
                # schema. Never replace it with an older manifest on read.
                raise
            except (OSError, ValueError, TypeError):
                mirror = None
            if mirror != current:
                # The valid manifest is authoritative outside an incomplete
                # write-ahead transaction. This heals damaged/stale mirrors.
                _atomic_bytes(self.backup, self._serialize(current))
        return current

    @staticmethod
    def _serialize(records: dict[str, dict[str, Any]]) -> bytes:
        return json.dumps(
            {"schema_version": 1, "profiles": records},
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ).encode("utf-8")

    def _write(self, records: dict[str, dict[str, Any]]) -> None:
        """Persist manifest and its mirror, in that order."""
        for path in (self.manifest, self.backup):
            if path.exists() or path.is_symlink():
                _check_private_file(path)
        content = self._serialize(records)
        _atomic_bytes(self.manifest, content)
        _atomic_bytes(self.backup, content)

    @staticmethod
    def _encode_bytes(content: bytes | None) -> str | None:
        return (
            base64.b64encode(content).decode("ascii") if content is not None else None
        )

    @staticmethod
    def _decode_bytes(raw: object) -> bytes | None:
        if raw is None:
            return None
        if not isinstance(raw, str) or len(raw) > _MAX_JOURNAL_ENCODED_BYTES:
            message = "malformed profile transaction content"
            raise ValueError(message)
        return base64.b64decode(raw, validate=True)

    def _replay_file(
        self, name: str, before: bytes | None, after: bytes | None
    ) -> None:
        """Apply verified file state; refuse out-of-band modifications."""
        path = self.agent_dir / f"{name}.md"
        if path.exists() or path.is_symlink():
            _check_private_file(path)
            current = path.read_bytes()
        else:
            current = None
        if current == after:
            return
        if current != before:
            message = (
                f"managed profile {name} differs from both journal versions; "
                "manual recovery required, refusing overwrite"
            )
            raise RuntimeError(message)
        if after is None:
            if current is not None:
                _unlink_durable(path)
        elif current is None:
            _exclusive_create(path, after)
        else:
            _atomic_bytes(path, after)

    def _replay_journal(self, record: dict[str, Any]) -> None:
        """Complete an interrupted write-ahead operation idempotently."""
        if record.get("schema_version") != 1:
            message = "unknown managed-profile transaction format"
            raise ValueError(message)
        raw_name = record.get("name")
        if not isinstance(raw_name, str) or _safe_name(raw_name) != raw_name:
            message = "invalid managed-profile transaction name"
            raise ValueError(message)
        raw_before: object = record.get("before")
        raw_after: object = record.get("after")
        if (raw_before is not None and not isinstance(raw_before, dict)) or (
            raw_after is not None and not isinstance(raw_after, dict)
        ):
            message = "invalid managed-profile transaction metadata"
            raise ValueError(message)
        before_record = cast("dict[str, Any] | None", raw_before)
        after_record = cast("dict[str, Any] | None", raw_after)
        before = self._decode_bytes(record.get("before_content"))
        after = self._decode_bytes(record.get("after_content"))
        if (before is None) != (before_record is None) or (
            (after is None) != (after_record is None)
        ):
            message = "inconsistent managed-profile transaction ownership"
            raise ValueError(message)
        for entry, content in ((before_record, before), (after_record, after)):
            if (
                entry is not None
                and content is not None
                and entry.get("sha256") != _checksum(content)
            ):
                message = "managed-profile journal checksum mismatch"
                raise ValueError(message)
        name = raw_name
        records = self._read()
        existing = records.get(name)
        if existing not in (before_record, after_record):
            message = "managed-profile manifest changed during recovery"
            raise RuntimeError(message)
        self._replay_file(name, before, after)
        if after_record is None:
            records.pop(name, None)
        else:
            records[name] = after_record
        self._write(records)
        _unlink_durable(self.journal)

    def _recover_pending(self) -> None:
        """Recover a pending mutation before any new profile operation."""
        if self.journal.is_symlink():
            message = "managed-profile journal must not be a symlink"
            raise ValueError(message)
        if self.journal.exists():
            _check_private_file(self.journal)
            try:
                content: object = json.loads(self.journal.read_text())
            except (OSError, ValueError) as exc:
                message = "invalid managed-profile journal; manual recovery required"
                raise RuntimeError(message) from exc
            if not isinstance(content, dict):
                message = "managed-profile journal is not an object"
                raise TypeError(message)
            self._replay_journal(cast("dict[str, Any]", content))
        else:
            self._read()
        # Any cooperative writer owns the global lock, so no other live
        # writer can be holding a temp file of our exact mkstemp prefix.
        for temp in self.agent_dir.glob(".subagents-new-*"):
            if temp.is_file() and not temp.is_symlink():
                _check_private_file(temp)
                _unlink_durable(temp)

    def _transition(
        self,
        name: str,
        before_record: dict[str, Any] | None,
        after_record: dict[str, Any] | None,
        before: bytes | None,
        after: bytes | None,
    ) -> None:
        """Commit one profile mutation with a durable recovery journal."""
        if self.journal.exists() or self.journal.is_symlink():
            message = "unfinished managed-profile journal; refusing new mutation"
            raise RuntimeError(message)
        if any(
            value is not None and len(value) > _MAX_PROFILE_BYTES
            for value in (before, after)
        ):
            message = "managed profile exceeds maximum transaction size"
            raise ValueError(message)
        transaction = {
            "schema_version": 1,
            "name": name,
            "before": before_record,
            "after": after_record,
            "before_content": self._encode_bytes(before),
            "after_content": self._encode_bytes(after),
        }
        _atomic_bytes(
            self.journal,
            json.dumps(transaction, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )
        self._checkpoint("after_journal")
        self._replay_file(name, before, after)
        self._checkpoint("after_file")
        records = self._read()
        if records.get(name) != before_record:
            message = "managed-profile state changed during transaction"
            raise RuntimeError(message)
        if after_record is None:
            records.pop(name, None)
        else:
            records[name] = after_record
        for path in (self.manifest, self.backup):
            if path.exists() or path.is_symlink():
                _check_private_file(path)
        encoded = self._serialize(records)
        _atomic_bytes(self.manifest, encoded)
        self._checkpoint("after_manifest")
        _atomic_bytes(self.backup, encoded)
        self._checkpoint("after_backup")
        _unlink_durable(self.journal)

    @staticmethod
    def _checkpoint(_stage: str) -> None:
        """Test-only seam for deterministic process-crash injection."""

    def _uses(self) -> UseRegistry:
        """Lazily initialise one durable registry per shared profile directory."""
        if self._use_registry is None:
            self._use_registry = UseRegistry(self.uses_path)
        return self._use_registry

    def _require_unused(self, name: str) -> None:
        count = self._uses().count(name)
        if count:
            message = (
                f"profile {name} has {count} unresolved run reservation(s); "
                "inspect list_profile_uses before modifying it"
            )
            raise ValueError(message)

    def reserve_use(self, name: str) -> ProfileUse | None:
        """Reserve an MCP-owned profile, or return None for unmanaged entries.

        The shared manifest lock serialises reservations with updates and
        deletes from every cooperating MCP deployment.
        """
        identifier = _safe_name(name)
        with self._locked():
            records = self._read()
            if identifier not in records:
                return None
            self._owned_file(identifier, records[identifier])
            token = self._uses().reserve(identifier)
            return ProfileUse(
                self, identifier, token, read_only=records[identifier]["read_only"]
            )

    def bind_use(
        self,
        token: str,
        run_id: str,
        session_id: str,
        state_path: Path | None,
    ) -> None:
        """Associate a reservation with its native session and state store."""
        with self._locked(recover=False):
            self._uses().bind(token, run_id, session_id, state_path)

    def release_use(self, token: str) -> None:
        """Remove an exact confirmed-terminal reservation."""
        with self._locked(recover=False):
            self._uses().release(token)

    def list_uses(self, name: str | None = None) -> list[dict[str, Any]]:
        """Show active and interrupted reservations across all deployments."""
        identifier = _safe_name(name) if name else None
        with self._locked(recover=False):
            return self._uses().list(identifier)

    def reconcile_uses(
        self, name: str | None = None, *, min_age_s: float = 0
    ) -> dict[str, Any]:
        """Release only leases proven terminal by durable matching run state.

        Unknown reservations, ambiguous prompt dispatches and interrupted
        runs are deliberately retained; absence of a live PID is no proof.
        """
        newest = time.time() - min_age_s
        identifier = _safe_name(name) if name else None
        with self._locked(recover=False):
            registry = self._uses()
            rows = registry.list(identifier)
            cleared: list[str] = []
            blocked: list[dict[str, Any]] = []
            for entry in rows:
                if entry["created_at"] <= newest and registry.confirmed_terminal(entry):
                    registry.release(cast("str", entry["token"]))
                    cleared.append(cast("str", entry["token"]))
                else:
                    blocked.append(entry)
            return {"cleared": cleared, "unresolved": blocked}

    def administrative_release(
        self,
        token: str,
        name: str,
        session_id: str | None,
        reason: str,
        reviewer: str,
    ) -> dict[str, Any]:
        """Audited host-approved override for a verified abandoned reservation."""
        identifier = _safe_name(name)
        with self._locked(recover=False):
            return self._uses().administrative_release(
                token, identifier, session_id, reason, reviewer
            )

    def release_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        """Read the durable administrative-release trail."""
        with self._locked(recover=False):
            return self._uses().audit(limit)

    def _owned_file(self, name: str, record: dict[str, Any]) -> Path:
        path = self.agent_dir / f"{name}.md"
        _check_private_file(path)
        content = path.read_bytes()
        if _checksum(content) != record["sha256"]:
            message = f"profile {name} changed outside the MCP; refusing overwrite"
            raise ValueError(message)
        return path

    def list(self) -> list[dict[str, Any]]:
        """List managed profile metadata and detect external edits."""
        with self._locked():
            records = self._read()
            result: list[dict[str, Any]] = []
            for name, entry in sorted(records.items()):
                try:
                    self._owned_file(name, entry)
                    outdated = _checksum(_render(entry)) != entry["sha256"]
                except (OSError, ValueError, TypeError):
                    healthy, outdated = False, False
                else:
                    healthy = True
                result.append(
                    {
                        "name": name,
                        "revision": entry["revision"],
                        "description": entry["description"],
                        "model": entry["model"],
                        "read_only": entry["read_only"],
                        "steps": entry["steps"],
                        "mcp": entry.get("mcp"),
                        "healthy": healthy,
                        # Still has the rules of an earlier version; any
                        # update_profile call renews them.
                        "outdated": outdated,
                        "active_or_uncertain_uses": self._uses().count(name),
                        "managed": True,
                    }
                )
            return result

    def get(self, name: str) -> dict[str, Any]:
        """Read a managed profile, including reusable instructions."""
        identifier = _safe_name(name)
        with self._locked():
            records = self._read()
            if identifier not in records:
                message = f"not an MCP-managed profile: {identifier}"
                raise ValueError(message)
            self._owned_file(identifier, records[identifier])
            return {
                "name": identifier,
                "mcp": None,
                **records[identifier],
                "managed": True,
            }

    def create(  # noqa: PLR0913 - explicit reusable profile fields
        self,
        name: str,
        description: str,
        instructions: str,
        *,
        model: str | None = None,
        read_only: bool = True,
        steps: int = 80,
        mcp: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create only a new, unoccupied mcp-* profile file."""
        identifier = _safe_name(name)
        access = normalise_mcp(mcp, read_only=read_only)
        content = _profile_document(
            description,
            instructions,
            model=model,
            read_only=read_only,
            steps=steps,
            mcp=access,
        )
        target = self.agent_dir / f"{identifier}.md"
        with self._locked():
            records = self._read()
            if len(records) >= _MAX_MANAGED_PROFILES:
                message = "maximum of 100 managed reusable profiles reached"
                raise ValueError(message)
            if identifier in records or target.exists() or target.is_symlink():
                message = f"profile already exists: {identifier}"
                raise FileExistsError(message)
            record: dict[str, Any] = {
                "revision": 1,
                "sha256": _checksum(content),
                "description": description.strip(),
                "instructions": instructions.strip(),
                "model": model,
                "read_only": read_only,
                "steps": steps,
                "mcp": access,
            }
            self._transition(identifier, None, record, None, content)
            return {
                "name": identifier,
                "revision": 1,
                "mcp": access,
                "managed": True,
            }

    def update(  # noqa: PLR0913 - explicit optional update fields
        self,
        name: str,
        *,
        expected_revision: int,
        description: str | None = None,
        instructions: str | None = None,
        model: str | None = None,
        clear_model: bool = False,
        read_only: bool | None = None,
        steps: int | None = None,
        mcp: list[str] | None = None,
    ) -> dict[str, Any]:
        """Update only a matching owned revision; refuse out-of-band edits."""
        identifier = _safe_name(name)
        if type(expected_revision) is not int or expected_revision < 1:
            message = "expected_revision must be a positive integer"
            raise ValueError(message)
        if clear_model and model is not None:
            message = "specify model or clear_model, not both"
            raise ValueError(message)
        with self._locked():
            records = self._read()
            if identifier not in records:
                message = "cannot update an unmanaged profile"
                raise ValueError(message)
            old = records[identifier]
            if old["revision"] != expected_revision:
                message = f"stale profile revision; expected {old['revision']}"
                raise ValueError(message)
            self._require_unused(identifier)
            path = self._owned_file(identifier, old)
            old_bytes = path.read_bytes()
            selected = (
                None if clear_model else model if model is not None else old["model"]
            )
            desc = description if description is not None else old["description"]
            text = instructions if instructions is not None else old["instructions"]
            ro = read_only if read_only is not None else old["read_only"]
            amount = steps if steps is not None else old["steps"]
            access = normalise_mcp(
                mcp if mcp is not None else old.get("mcp"), read_only=ro
            )
            content = _profile_document(
                desc, text, model=selected, read_only=ro, steps=amount, mcp=access
            )
            changed = {
                "revision": expected_revision + 1,
                "sha256": _checksum(content),
                "description": desc.strip(),
                "instructions": text.strip(),
                "model": selected,
                "read_only": ro,
                "steps": amount,
                "mcp": access,
            }
            self._transition(identifier, old, changed, old_bytes, content)
            return {
                "name": identifier,
                "revision": changed["revision"],
                "mcp": access,
                "managed": True,
            }

    def refresh(self) -> dict[str, list[str]]:
        """Rewrite profiles that still have an earlier version's rules.

        A profile with a run that is not known to have ended keeps its file,
        since OpenCode would apply the new rules in the middle of that run. A
        recent reservation counts as one: another service may have made it to
        continue a finished run, and not have saved yet that it runs again.
        """
        self.reconcile_uses(min_age_s=_RECENT_USE_S)
        result: dict[str, list[str]] = {"refreshed": [], "in_use": [], "failed": []}
        with self._locked():
            for name, old in sorted(self._read().items()):
                try:
                    before = self._owned_file(name, old).read_bytes()
                    after = _render(old)
                except (OSError, ValueError, TypeError):
                    result["failed"].append(name)
                    continue
                if after == before:
                    continue
                if self._uses().count(name):
                    result["in_use"].append(name)
                    continue
                changed = {
                    **old,
                    "revision": old["revision"] + 1,
                    "sha256": _checksum(after),
                }
                self._transition(name, old, changed, before, after)
                result["refreshed"].append(name)
        return result

    def delete(
        self, name: str, *, expected_revision: int, confirm: bool = False
    ) -> dict[str, Any]:
        """Delete one owned profile only with explicit confirmation."""
        identifier = _safe_name(name)
        if type(expected_revision) is not int or expected_revision < 1:
            message = "expected_revision must be a positive integer"
            raise ValueError(message)
        if confirm is not True:
            message = "confirm=true is required to delete a reusable profile"
            raise ValueError(message)
        with self._locked():
            records = self._read()
            if identifier not in records:
                message = f"cannot delete unmanaged profile {identifier}"
                raise ValueError(message)
            record = records[identifier]
            if record["revision"] != expected_revision:
                message = f"stale profile revision; expected {record['revision']}"
                raise ValueError(message)
            self._require_unused(identifier)
            target = self._owned_file(identifier, record)
            old_content = target.read_bytes()
            self._transition(identifier, record, None, old_content, None)
            return {"name": identifier, "deleted": True}
