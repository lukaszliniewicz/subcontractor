"""Subcontractor: an MCP server that hands work to OpenCode agents.

Exposes durable OpenCode v2 agent sessions as de-facto subagent spawning
for MCP clients that have no subagent concept of their own (e.g. ChatGPT).

Targets MCP spec ``2026-07-28`` (stateless Streamable HTTP core) via the
Python SDK v2 API (``mcp.server.mcpserver.MCPServer``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer

from subcontractor import __version__
from subcontractor.child_agents import READ_ONLY_SUBAGENTS, normalise_subagents
from subcontractor.codex_backend import is_codex_model
from subcontractor.controller import OpenCodeController, RunPhase, WaitUntil
from subcontractor.dashboard import RunningDashboard, start_dashboard
from subcontractor.model_policy import validate_model
from subcontractor.opencode_binary import INSTALL_HINT, resolve_opencode_binary
from subcontractor.operations import RunOperations
from subcontractor.profile_rules import mcp_servers, shares_prefix
from subcontractor.profile_store import ProfileStore
from subcontractor.quota import QuotaUnavailableError, QuotaWindow, quota_report

if TYPE_CHECKING:
    import socket
    from collections.abc import AsyncGenerator, Sequence
    from typing import Any

SERVER_NAME = "subcontractor"

# How long open connections may delay a stop.
_DRAIN_TIMEOUT_S = 3


OPENCODE_BIN = resolve_opencode_binary()
OPENCODE_CONFIG = Path.home() / ".config" / "opencode" / "opencode.json"
OPENCODE_CONFIG_JSONC = Path.home() / ".config" / "opencode" / "opencode.jsonc"
OPENCODE_AGENT_DIRS = (
    Path.home() / ".config" / "opencode" / "agent",
    Path.home() / ".config" / "opencode" / "agents",
)

# Default model; profiles and explicit, allowlisted selections may override it.
PINNED_MODEL = os.environ.get(
    "OPENCODE_SUBAGENTS_MODEL",
    "opencode-go/deepseek-v4.1-flash",
)

DEFAULT_WAIT_S = float(os.environ.get("OPENCODE_SUBAGENTS_DEFAULT_WAIT_S", "42"))
MAX_WAIT_S = float(os.environ.get("OPENCODE_SUBAGENTS_MAX_WAIT_S", "50"))
MAX_ATTENTION_WAIT_S = float(
    os.environ.get("OPENCODE_SUBAGENTS_MAX_ATTENTION_WAIT_S", "600")
)
MAX_OUTPUT_CHARS = int(os.environ.get("OPENCODE_SUBAGENTS_MAX_OUTPUT_CHARS", "60000"))
# Colon-separated directory allowlist. Empty = allow any local path
# (explicitly chosen for this installation; set the env var to restrict).
ALLOWED_ROOTS = [
    Path(p).expanduser().resolve()
    for p in os.environ.get("OPENCODE_SUBAGENTS_ALLOWED_ROOTS", "").split(os.pathsep)
    if p.strip()
]
DEFAULT_SEARCH_DEPTH = int(os.environ.get("OPENCODE_SUBAGENTS_SEARCH_DEPTH", "6"))
MAX_SEARCH_DEPTH = int(os.environ.get("OPENCODE_SUBAGENTS_MAX_SEARCH_DEPTH", "12"))
DEFAULT_SEARCH_LIMIT = int(os.environ.get("OPENCODE_SUBAGENTS_SEARCH_LIMIT", "50"))
MAX_SEARCH_LIMIT = int(os.environ.get("OPENCODE_SUBAGENTS_MAX_SEARCH_LIMIT", "200"))
DEFAULT_RUN_PAGE_SIZE = 50
MAX_RUN_PAGE_SIZE = 200
DOCTOR_FAILURE_LIMIT = 5
PROJECT_MARKERS = (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod")
PRUNED_SEARCH_ROOTS = {Path("/proc"), Path("/sys"), Path("/dev"), Path("/run")}
PRUNED_SEARCH_NAMES = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".cache",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
}
SEARCH_MAX_ENTRIES = int(
    os.environ.get("OPENCODE_SUBAGENTS_SEARCH_MAX_ENTRIES", "20000")
)
MAX_ADVERTISED_MODELS = 200
MAX_FOUND_MODELS = 50
# "catalogue" lets clients launch any enabled model from a connected OpenCode
# provider; "allowlist" restricts them to the curated allowed_models.
MODEL_ACCESS = os.environ.get("OPENCODE_SUBAGENTS_MODEL_ACCESS", "catalogue").strip()
_INTERNAL_OPEN_CODE_PROFILES = frozenset({"title", "summary", "compaction"})
SEARCH_MAX_DURATION_S = float(
    os.environ.get("OPENCODE_SUBAGENTS_SEARCH_MAX_DURATION_S", "3.0")
)


MUSE_ALTERNATIVE = "opencode-go/muse-spark-1.3-contributor"


def _initial_models() -> list[str]:
    """Seed a bounded trusted default, never from arbitrary Markdown profiles."""
    raw = os.environ.get("OPENCODE_SUBAGENTS_ALLOWED_MODELS", "").strip()
    models = (
        [part.strip() for part in raw.split(",") if part.strip()]
        if raw
        else [PINNED_MODEL, MUSE_ALTERNATIVE]
    )
    ceiling = _host_model_ceiling()
    if not raw and ceiling is not None:
        # Native profiles must not silently widen security policy; the
        # operator controls the ceiling independently of that directory.
        models = [name for name in models if name in ceiling] or list(ceiling)
    return sorted(set(models))


def _host_model_ceiling() -> list[str] | None:
    raw = os.environ.get("OPENCODE_SUBAGENTS_MODEL_CEILING", "").strip()
    return [x.strip() for x in raw.split(",") if x.strip()] if raw else None


STATE_PATH = (
    Path(
        os.environ.get(
            "OPENCODE_SUBAGENTS_STATE_PATH",
            str(
                Path.home() / ".local" / "state" / "opencode-subagents" / "runs.sqlite3"
            ),
        )
    )
    .expanduser()
    .resolve()
)
PROFILE_STORE = ProfileStore(OPENCODE_AGENT_DIRS[0])
PROFILE_MUTATIONS_ENABLED = os.environ.get(
    "OPENCODE_SUBAGENTS_PROFILE_MUTATIONS_ENABLED", "1"
).lower() in {"1", "true", "yes", "on"}
PROFILE_ADMIN_RELEASE_ENABLED = os.environ.get(
    "OPENCODE_SUBAGENTS_ALLOW_FORCED_PROFILE_RELEASE", "0"
).lower() in {"1", "true", "yes", "on"}


def _dashboard_port() -> int | None:
    """Read the dashboard port; unset, 0 or invalid leaves it disabled."""
    raw = os.environ.get("OPENCODE_SUBAGENTS_DASHBOARD_PORT", "").strip()
    if raw in {"", "0"}:
        return None
    try:
        port = int(raw)
    except ValueError:
        port = -1
    if not 0 < port < 65_536:  # noqa: PLR2004 - TCP port range
        logging.getLogger(__name__).error(
            "Ignoring invalid OPENCODE_SUBAGENTS_DASHBOARD_PORT=%r; dashboard off",
            raw,
        )
        return None
    return port


DASHBOARD_PORT = _dashboard_port()


async def _start_dashboard() -> RunningDashboard | None:
    """Start the optional operator dashboard without risking the MCP service."""
    if DASHBOARD_PORT is None:
        return None
    try:
        dashboard = await start_dashboard(
            _operations(),
            port=DASHBOARD_PORT,
            state_dir=STATE_PATH.parent,
            version=__version__,
            mcp_url=_mcp_url,
            # Without the open MCP port, the sign-in is all that protects the
            # runs, so it ends with the service. One file for each database.
            sessions_path=STATE_PATH.with_name(f"{STATE_PATH.name}.sign-ins.json")
            if _mcp_url
            else None,
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "Operator dashboard failed to start; the MCP server continues without it"
        )
        return None
    sys.stderr.write(
        f"Operator dashboard on {dashboard.url} "
        f"(login link in {dashboard.login_url_path})\n"
    )
    return dashboard


_dashboard: RunningDashboard | None = None
# Where clients connect, for the dashboard to show; set when serving over HTTP.
_mcp_url: str | None = None


@asynccontextmanager
async def _controller_lifespan(_server: MCPServer[None]) -> AsyncGenerator[None]:
    """Keep autonomous run monitoring alive for the entire MCP server lifetime."""
    global _dashboard  # noqa: PLW0603 - one dashboard per service process
    controller.start_monitoring()
    dashboard = await _start_dashboard()
    _dashboard = dashboard
    try:
        yield
    finally:
        _dashboard = None
        try:
            # Closing first ends open dashboard event streams promptly.
            await controller.close()
        finally:
            if dashboard is not None:
                await dashboard.stop()


mcp = MCPServer(
    SERVER_NAME,
    version=__version__,
    lifespan=_controller_lifespan,
    instructions=(
        "Controls durable agent sessions, in OpenCode and optionally Codex, for "
        "multiple orchestrators. "
        "Start with doctor, list_models and list_agents. Choose a primary agent: "
        "plan for analysis (no editing tools, but it can run shell commands), "
        "build for implementation, or a specialised "
        "profile for its documented purpose. To use a specific model, look up "
        "its exact ID with find_models (e.g. find_models('kimi k3')) and pass "
        "it as run_agent(model=...); otherwise the profile model or default "
        "applies. Models named codex/... run in Codex, with the agents plan and "
        "build only. Manage the default, curated allowlist, fallbacks and access "
        "mode via configure_models; "
        "switch_agent_model changes an existing session for subsequent turns. "
        "Before a batch or a long run, check_quota says whether the model's quota "
        "allows it. "
        "Use find_paths for workdirs. Keep run IDs and activity cursors. "
        "Use run_agent(wait_s=0) if you can do useful work meanwhile. Otherwise use "
        "until='attention' to wait for a result or a decision instead of watching "
        "routine progress. Set wait_s below your client's tool deadline. Use one "
        "background shell waiter for long tasks if your host notifies on completion. "
        "Runs persist after a wait times out; don't relaunch because it timed out. "
        "Use list_runs/recover_run to recover "
        "after a restart. Use message_agent to steer, queue or interrupt; answer "
        "pending permissions with respond_agent and cancel via cancel_agent. "
        "Status needs_input means the agent is blocked on its own question (or "
        "an MCP server's form) until someone replies: the snapshot's "
        "pending_inputs carry the questions; answer them with answer_agent, or "
        "pass dismiss=true so the agent proceeds on stated assumptions. "
        "message_agent is refused while a question or permission is pending. "
        "Never assume cancellation succeeded when status is cancel_unconfirmed. "
        "Only profiles created with create_profile can be updated/deleted through "
        "this MCP; do not overwrite existing native OpenCode profiles. Name the "
        "MCP tools such a profile needs in its mcp field; a read-only one has "
        "none otherwise. "
        "Share runs carefully: separate orchestrators can view/control them, "
        "and simultaneous filesystem edits need separate Git worktrees. "
        "For code changes, run checks and request an independent review before "
        "pushing or deploying. A run that hits a short provider rate limit or "
        "server error stays running while the service retries it (the snapshot "
        "shows a retry object); only when those retries are used up does it "
        "switch to a configured fallback model. Quota and routing errors switch "
        "at once to a fallback they do not affect (another provider's or, after "
        "a used-up quota, a free model), or fail when there is none."
    ),
)

controller = OpenCodeController(
    OPENCODE_BIN,
    PINNED_MODEL,
    max_output_chars=MAX_OUTPUT_CHARS,
    state_path=STATE_PATH,
    max_concurrent_runs=int(
        os.environ.get("OPENCODE_SUBAGENTS_MAX_CONCURRENT_RUNS", "8")
    ),
    monitor_interval_s=float(
        os.environ.get("OPENCODE_SUBAGENTS_MONITOR_INTERVAL_S", "10")
    ),
    retention_days=float(os.environ.get("OPENCODE_SUBAGENTS_RETENTION_DAYS", "7")),
    prune_opencode=os.environ.get("OPENCODE_SUBAGENTS_PRUNE_OPENCODE", "1").lower()
    not in {"0", "false", "no", "off"},
    prune_dry_run=os.environ.get("OPENCODE_SUBAGENTS_PRUNE_DRY_RUN", "0").lower()
    in {"1", "true", "yes", "on"},
    allowed_models=_initial_models(),
    model_ceiling=_host_model_ceiling(),
    model_access=MODEL_ACCESS,
    codex_binary=os.environ.get("OPENCODE_SUBAGENTS_CODEX_BIN", "codex"),
)


def _operations() -> RunOperations:
    """Bind run operations to the current controller and profile store."""
    return RunOperations(controller, PROFILE_STORE)


def _as_mapping(value: Any) -> dict[str, Any]:  # noqa: ANN401 - JSON boundary is inherently untyped
    """Type a decoded JSON value as a string-keyed mapping ({} if not a dict).

    Centralizes the ``Any`` -> ``dict[str, Any]`` narrowing so strict typing
    never sees ``isinstance``-narrowed ``dict[Unknown, Unknown]`` values.
    """
    if not isinstance(value, dict):
        return {}
    return cast("dict[str, Any]", value)


class WorkdirResolutionError(ValueError):
    """Structured working-directory resolution error."""

    def __init__(
        self,
        code: str,
        message: str,
        candidates: list[str] | None = None,
    ) -> None:
        """Initialize the error with a stable code and optional candidates."""
        super().__init__(message)
        self.code = code
        self.candidates = candidates or []


def _path_is_allowed(path: Path) -> bool:
    """Return whether a path falls within the configured allowlist."""
    return not ALLOWED_ROOTS or any(
        path == root or root in path.parents for root in ALLOWED_ROOTS
    )


def _resolve_search_root(root: str) -> Path:
    """Resolve a path-search root, including convenient home/root aliases."""
    value = (root or (str(ALLOWED_ROOTS[0]) if ALLOWED_ROOTS else "/")).strip()
    lowered = value.casefold()
    if lowered in {"home", "~"}:
        resolved = Path.home().resolve()
    elif lowered in {"root", "/"}:
        resolved = Path("/")
    else:
        resolved = Path(value).expanduser().resolve()
    if not resolved.is_dir():
        msg = f"search root is not an existing directory: {root}"
        raise ValueError(msg)
    if not _path_is_allowed(resolved):
        msg = f"search root {resolved} is outside OPENCODE_SUBAGENTS_ALLOWED_ROOTS"
        raise ValueError(msg)
    return resolved


def _project_markers(path: Path) -> list[str]:
    """Return lightweight project/repository markers present in a directory."""
    if not path.is_dir():
        return []
    return [marker for marker in PROJECT_MARKERS if (path / marker).exists()]


def _search_budget_exhausted(examined: int, deadline: float) -> bool:
    """Bound traversal work even for queries producing no matches."""
    return examined > SEARCH_MAX_ENTRIES or time.monotonic() >= deadline


def _bounded_directory_entries(
    directory_path: Path, examined: int, deadline: float
) -> tuple[list[os.DirEntry[str]], int, bool]:
    """Collect at most the remaining search budget from one directory."""
    entries: list[os.DirEntry[str]] = []
    with os.scandir(directory_path) as iterator:
        for entry in iterator:
            examined += 1
            if _search_budget_exhausted(examined, deadline):
                return entries, examined, True
            entries.append(entry)
    return entries, examined, False


def _find_paths_sync(  # noqa: C901 - bounded traversal has several safety guards
    query: str,
    root: Path,
    kind: str,
    max_depth: int,
    limit: int,
) -> tuple[list[dict[str, object]], bool, int]:
    """Search filesystem entry names beneath root without following symlinks."""
    needle = query.casefold()
    path_query = os.sep in query
    matches: list[dict[str, object]] = []
    skipped_errors = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    examined = 0
    deadline = time.monotonic() + SEARCH_MAX_DURATION_S

    while stack:
        if _search_budget_exhausted(examined, deadline):
            return matches, True, skipped_errors
        current, depth = stack.pop()
        try:
            entries, examined, truncated = _bounded_directory_entries(
                current, examined, deadline
            )
        except OSError:
            skipped_errors += 1
            continue
        if truncated:
            return matches, True, skipped_errors

        is_root = current == Path("/")
        preferred = {"home": 0, "mnt": 1, "opt": 2, "srv": 3, "var": 4}
        entries.sort(
            key=lambda entry: (
                preferred.get(entry.name, 10) if is_root else 0,
                entry.name.casefold(),
            )
        )
        directories: list[Path] = []
        for entry in entries:
            if time.monotonic() >= deadline:
                return matches, True, skipped_errors
            entry_path = Path(entry.path)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
                is_link = entry.is_symlink()
            except OSError:
                skipped_errors += 1
                continue

            entry_kind = (
                "directory"
                if is_dir
                else "file"
                if is_file
                else "symlink"
                if is_link
                else "other"
            )
            relative = str(entry_path.relative_to(root))
            match_target = relative if path_query else entry.name
            kind_matches = kind in {"any", entry_kind}
            if kind_matches and needle in match_target.casefold():
                item: dict[str, object] = {
                    "name": entry.name,
                    "path": str(entry_path),
                    "kind": entry_kind,
                    "depth": depth + 1,
                }
                if is_dir:
                    markers = _project_markers(entry_path)
                    if markers:
                        item["project_markers"] = markers
                matches.append(item)
                if len(matches) >= limit:
                    return matches, True, skipped_errors

            child_depth = depth + 1
            if (
                is_dir
                and not is_link
                and child_depth < max_depth
                and entry_path not in PRUNED_SEARCH_ROOTS
                and entry.name not in PRUNED_SEARCH_NAMES
            ):
                directories.append(entry_path)

        stack.extend((directory, depth + 1) for directory in reversed(directories))

    return matches, False, skipped_errors


def _workdir_candidates(name: str) -> list[str]:
    """Find plausible home-directory matches for a missing working directory."""
    if not name:
        return []
    matches, truncated, _ = _find_paths_sync(
        name,
        ALLOWED_ROOTS[0] if ALLOWED_ROOTS else Path.home().resolve(),
        "directory",
        min(DEFAULT_SEARCH_DEPTH, MAX_SEARCH_DEPTH),
        20,
    )
    if truncated:
        # A partial tree cannot establish that a directory name is unique.
        return []
    exact = [
        str(item["path"])
        for item in matches
        if str(item["name"]).casefold() == name.casefold()
    ]
    if exact:
        return exact
    return [str(item["path"]) for item in matches if item.get("project_markers")]


def _resolve_workdir(path: str) -> Path:
    """Resolve a workdir directly or by a unique home-directory name match."""
    raw = path.strip()
    if not raw:
        code = "WORKDIR_NOT_FOUND"
        msg = "path must be a non-empty string"
        raise WorkdirResolutionError(code, msg)
    direct = Path(raw).expanduser().resolve()
    if direct.is_dir():
        if not _path_is_allowed(direct):
            msg = f"path {direct} is outside OPENCODE_SUBAGENTS_ALLOWED_ROOTS"
            code = "WORKDIR_NOT_ALLOWED"
            raise WorkdirResolutionError(code, msg)
        return direct

    candidates = [
        candidate
        for candidate in _workdir_candidates(Path(raw).name)
        if _path_is_allowed(Path(candidate))
    ]
    if len(candidates) == 1:
        return Path(candidates[0]).resolve()
    if len(candidates) > 1:
        msg = f"working directory is ambiguous: {path}"
        code = "WORKDIR_AMBIGUOUS"
        raise WorkdirResolutionError(code, msg, candidates)
    msg = f"path is not an existing directory: {path}; use find_paths to discover it"
    code = "WORKDIR_NOT_FOUND"
    raise WorkdirResolutionError(code, msg)


@mcp.tool()
async def find_paths(
    query: str,
    root: str = "",
    kind: str = "any",
    max_depth: int = DEFAULT_SEARCH_DEPTH,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> str:
    """Find files or directories by name beneath a filesystem root.

    ``root`` defaults to the first allowed root (or ``/`` if unrestricted).
    It also accepts ``home`` or ``~`` to search the user's home directory.
    ``kind`` may be ``any``, ``directory``/``dir``, or ``file``.
    Search is case-insensitive,
    bounded by ``max_depth`` and ``limit``, does not follow symlinks, and prunes
    Linux pseudo-filesystems such as /proc, /sys, /dev, and /run.
    """
    if not query or not query.strip():
        return json.dumps(
            {"ok": False, "code": "INVALID_QUERY", "error": "query must be non-empty"}
        )
    normalized_kind = {
        "any": "any",
        "dir": "directory",
        "directory": "directory",
        "file": "file",
    }.get(kind.casefold())
    if normalized_kind is None:
        return json.dumps(
            {
                "ok": False,
                "code": "INVALID_KIND",
                "error": "kind must be any, directory/dir, or file",
            }
        )
    try:
        search_root = _resolve_search_root(root)
    except ValueError as exc:
        return json.dumps({"ok": False, "code": "INVALID_ROOT", "error": str(exc)})

    bounded_depth = max(1, min(int(max_depth), MAX_SEARCH_DEPTH))
    bounded_limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
    matches, truncated, skipped_errors = await asyncio.to_thread(
        _find_paths_sync,
        query.strip(),
        search_root,
        normalized_kind,
        bounded_depth,
        bounded_limit,
    )
    return json.dumps(
        {
            "ok": True,
            "query": query.strip(),
            "root": str(search_root),
            "kind": normalized_kind,
            "max_depth": bounded_depth,
            "matches": matches,
            "truncated": truncated,
            "skipped_errors": skipped_errors,
        }
    )


def _resolved_binary_path() -> str | None:
    """Return the canonical executable path when the configured binary exists."""
    binary_path = Path(OPENCODE_BIN).expanduser()
    if binary_path.is_absolute() and binary_path.is_file():
        return str(binary_path.resolve())
    return shutil.which(OPENCODE_BIN)


async def _default_model_problem() -> str | None:
    """Say so when new runs would start on a model no provider offers.

    Empty when all is well, None when OpenCode's list cannot be read.
    """
    default = controller.model_policy.default
    try:
        # Setup would replace a model that is only late with a free one.
        offered = await controller.catalogue_with(default)
        while default != controller.model_policy.default:  # Changed meanwhile.
            default = controller.model_policy.default
            offered = await controller.catalogue_with(default)
        free = sorted(await controller.free_models())
    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
        return None
    if default.partition("#")[0] in offered:
        return ""
    if is_codex_model(default):
        choose = "choose another default with configure_models(default_model=...)."
        if not controller.codex_enabled:
            return (
                f"The default model, {default}, runs in Codex, which is off. Turn it "
                f"on with configure_service(codex=true), or {choose}"
            )
        if not any(is_codex_model(model) for model in offered):
            return None  # Codex's own list could not be read.
        return f"Codex does not offer the default model, {default}; {choose}"
    return (
        f"No connected provider offers the default model, {default}. Sign in to its "
        "provider with 'opencode auth login', or choose another default with "
        "configure_models(default_model=...)"
        + (f"; free models: {', '.join(free[:3])}" if free else "")
        + "."
    )


@mcp.tool()
async def doctor() -> str:
    """Check OpenCode startup and API access; show recent retained run failures.

    ``problems`` says in plain words what to fix before starting runs. This
    does not run inference or read the model quota (see check_quota).
    """
    resolved_binary = await asyncio.to_thread(_resolved_binary_path)

    version = None
    error = None
    return_code = None
    try:
        proc = await asyncio.create_subprocess_exec(
            OPENCODE_BIN,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), 10.0)
            return_code = proc.returncode
            version = raw_out.decode("utf-8", "replace").strip() or None
            if proc.returncode != 0:
                error = raw_err.decode("utf-8", "replace").strip()[-2000:]
        except TimeoutError:
            proc.kill()
            await proc.wait()
            error = "opencode --version timed out"
    except OSError:
        error = f"OpenCode cannot be run ({OPENCODE_BIN}). {INSTALL_HINT}."

    api_ok = False
    api_info: dict[str, Any] = {}
    api_error = None
    if return_code == 0:
        try:
            api_info = await controller.health()
            api_ok = True
        except Exception as exc:  # noqa: BLE001 - doctor boundary reports backend errors
            api_error = f"{type(exc).__name__}: {exc}"
    background_jobs_api = api_ok and await controller.background_job_api_available()
    problems = [reason for reason in (error, api_error) if reason]
    model_problem = await _default_model_problem() if api_ok else None
    if model_problem:
        problems.append(model_problem)
    elif api_ok and model_problem is None:
        problems.append(
            f"The default model, {controller.model_policy.default}, could not be "
            "checked, because the list of models did not arrive. Try again in a minute."
        )

    recent_failures = [
        {
            "run_id": run["run_id"],
            "model": run["model"],
            "run_created_at": run["created_at"],
            "error": run["error"],
        }
        for run in controller.list_runs(status="failed", limit=DOCTOR_FAILURE_LIMIT)
    ]
    return json.dumps(
        {
            "ok": api_ok,
            "problems": problems,
            "server_version": __version__,
            "opencode_binary": OPENCODE_BIN,
            "resolved_binary": resolved_binary,
            "opencode_version": version,
            "model": controller.model_policy.default,
            # None: OpenCode could not be asked.
            "model_available": None if model_problem is None else not model_problem,
            "model_policy": controller.model_policy.as_dict(),
            "config_path": str(OPENCODE_CONFIG),
            "config_exists": OPENCODE_CONFIG.is_file(),
            "config_jsonc_exists": OPENCODE_CONFIG_JSONC.is_file(),
            "agent_dirs": [str(d) for d in OPENCODE_AGENT_DIRS],
            "agent_dirs_exist": [d.is_dir() for d in OPENCODE_AGENT_DIRS],
            "profile_mutations_enabled": PROFILE_MUTATIONS_ENABLED,
            "profile_admin_release_enabled": PROFILE_ADMIN_RELEASE_ENABLED,
            "api_ok": api_ok,
            "api_info": api_info,
            "api_error": api_error,
            "background_jobs_api": background_jobs_api,
            "recent_failed_runs": recent_failures,
            "home": str(Path.home()),
            "allowed_roots": [str(root) for root in ALLOWED_ROOTS],
            "max_concurrent_runs": controller.max_concurrent_runs,
            "service": controller.service_settings(),
            "monitoring": controller.monitoring,
            "monitor_interval_s": controller.monitor_interval_s,
            "default_wait_s": DEFAULT_WAIT_S,
            "max_activity_wait_s": MAX_WAIT_S,
            "max_attention_wait_s": MAX_ATTENTION_WAIT_S,
            "retention_days": controller.retention_days,
            "prune_opencode": controller.prune_opencode,
            "prune_dry_run": controller.prune_dry_run,
            "error": error,
        }
    )


def _bounded_wait(value: float | None, *, maximum: float | None = None) -> float:
    """Clamp MCP-facing waits below the ChatGPT tool-call danger zone."""
    requested = DEFAULT_WAIT_S if value is None else float(value)
    if not math.isfinite(requested):
        message = "wait_s must be finite"
        raise ValueError(message)
    return max(0.0, min(requested, MAX_WAIT_S if maximum is None else maximum))


async def _agent_profiles(
    directory: Path | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Use the OpenCode registry in the requested project context."""
    try:
        live = await controller.list_agents(directory)
    except Exception:  # noqa: BLE001 - model policy works while API is offline
        live = []
    if live:
        agents = [
            {
                "name": item.get("id") or item.get("name"),
                "mode": item.get("mode"),
                "model": _model_ref_to_str(item.get("model")),
                "description": item.get("description") or "",
            }
            for item in live
        ]
        return agents, "api"
    return _file_agents_snapshot()["agents"], "config"


_BUILTIN_MODEL_INHERITORS = frozenset(
    {
        "build",
        "plan",
        "general",
        "explore",
        "researcher",
        "scout",
        "title",
        "summary",
        "compaction",
    }
)


def _has_explicit_agent_model(name: str, directory: Path | None = None) -> bool:
    """Distinguish profile overrides from inherited global OpenCode config."""
    if _read_agent_markdown_files().get(name, {}).get("model"):
        return True
    cfg = _read_opencode_config()
    profiles = _as_mapping(cfg.get("agents") or cfg.get("agent"))
    if _as_mapping(profiles.get(name)).get("model"):
        return True
    if directory is not None:
        # Project-local Markdown profiles may override the global default.
        # OpenCode itself resolves nested projects at the requested location.
        for ancestor in (directory, *directory.parents):
            for parent in ("agent", "agents"):
                profile_file = ancestor / ".opencode" / parent / f"{name}.md"
                if profile_file.is_file():
                    try:
                        head = profile_file.read_text(encoding="utf-8").split("---", 2)
                    except OSError:
                        continue
                    if (
                        head
                        and head[0] == ""
                        and len(head) > 1
                        and any(
                            line.startswith("model:") for line in head[1].splitlines()
                        )
                    ):
                        return True
    return False


def _decorate_agent(
    profile: dict[str, Any],
    managed: set[str],
    source: str,
    directory: Path | None = None,
    catalogue: dict[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """Show effective model separately from the native configured model."""
    configured: object = profile.get("model")
    name = str(profile.get("name") or "")
    desired = configured if isinstance(configured, str) else None
    if (
        source == "config" or name in _BUILTIN_MODEL_INHERITORS
    ) and not _has_explicit_agent_model(name, directory):
        desired = None
    model = desired or controller.model_policy.default
    mode = str(profile.get("mode") or "")
    return {
        **profile,
        "configured_model": desired,
        "effective_model": model,
        "internal": name in _INTERNAL_OPEN_CODE_PROFILES,
        "launchable": mode in {"primary", "all"}
        and name not in _INTERNAL_OPEN_CODE_PROFILES
        and controller.model_policy.permits(model, catalogue),
        "model_allowed": controller.model_policy.permits(model, catalogue),
        "managed": name in managed,
    }


def _has_project_agent_config(directory: Path) -> bool:
    """Detect project-scoped profiles before relying on the global snapshot."""
    for ancestor in (directory, *directory.parents):
        folder = ancestor / ".opencode"
        if any(
            (folder / child).exists()
            for child in (
                "agent",
                "agents",
                "mode",
                "modes",
                "opencode.json",
                "opencode.jsonc",
            )
        ):
            return True
    return False


async def _effective_model_for_agent(
    agent: str, explicit_model: str | None, directory: Path | None = None
) -> str:
    """Refuse subagent entry points and resolve a profile's configured model."""
    project_scoped = directory is not None and await asyncio.to_thread(
        _has_project_agent_config, directory
    )
    if project_scoped:
        # Native OpenCode merges project and global agent definitions.
        agents, source = await _agent_profiles(directory)
        if source != "api":
            message = "project-specific OpenCode profiles could not be resolved"
            raise ValueError(message)
    else:
        # Global profiles can be read without starting OpenCode merely to
        # resolve a model; this keeps zero-wait HTTP launches responsive.
        snapshot = await asyncio.to_thread(_file_agents_snapshot)
        agents = snapshot["agents"]
        source = "config"
    match = next((entry for entry in agents if entry.get("name") == agent), None)
    if match is None and not project_scoped:
        agents, source = await _agent_profiles(directory)
        match = next((entry for entry in agents if entry.get("name") == agent), None)
    if match is None:
        message = f"unknown OpenCode agent profile: {agent}"
        raise ValueError(message)
    if agent in _INTERNAL_OPEN_CODE_PROFILES or match.get("mode") not in {
        "primary",
        "all",
    }:
        message = f"agent {agent!r} is an internal OpenCode profile, not an entry point"
        raise ValueError(message)
    profile_model = match.get("model")
    inherited = profile_model if isinstance(profile_model, str) else None
    if (
        source == "config" or agent in _BUILTIN_MODEL_INHERITORS
    ) and not _has_explicit_agent_model(agent, directory):
        # Native API and offline snapshot may include inherited global model.
        inherited = None
    return await controller.select_model(explicit_model, inherited)


@mcp.tool()
async def list_models(
    query: str = "",
    *,
    provider: str = "",
    include_available: bool = False,
    detail: bool = False,
) -> str:
    """Show the model policy and a per-provider summary of available models.

    To look up one model's exact ID, prefer find_models. Set
    include_available=true (optionally narrowed by provider/query substring)
    to list catalogue IDs; detail=true adds names, prices, limits and
    reasoning variants. Available means reported by OpenCode's connected
    providers, not that a provider is responding. No credentials are
    returned. The list is capped at 200 IDs.
    """
    payload: dict[str, Any] = {
        "ok": True,
        **controller.model_policy.as_dict(),
    }
    try:
        items = await controller.available_models(detail=detail)
    except Exception as exc:  # noqa: BLE001 - policy still readable offline
        payload["catalogue_error"] = f"{type(exc).__name__}: {exc}"
        return json.dumps(payload)
    providers: dict[str, int] = {}
    for item in items:
        name = str(item["model"]).partition("/")[0]
        providers[name] = providers.get(name, 0) + 1
    payload["providers"] = providers
    if controller.catalogue_missing_providers:
        payload["catalogue_incomplete"] = controller.catalogue_gap()
    payload["catalogue_count"] = len(items)
    payload["available_count"] = len(items)
    needle = query.strip().casefold()
    wanted_provider = provider.strip().casefold()
    if include_available or needle or wanted_provider:
        filtered = [
            item
            for item in items
            if (not needle or needle in str(item["model"]).casefold())
            and (
                not wanted_provider
                or str(item["model"]).partition("/")[0].casefold() == wanted_provider
            )
        ]
        payload["available_count"] = len(filtered)
        payload["available"] = filtered[:MAX_ADVERTISED_MODELS]
        payload["truncated"] = len(filtered) > MAX_ADVERTISED_MODELS
    return json.dumps(payload)


@mcp.tool()
async def find_models(query: str, provider: str = "", limit: int = 10) -> str:
    """Find a model's exact ID by name, e.g. "kimi k3", "sonnet 5.5", "glm flash".

    Every word must appear in the model ID, display name or family; results
    are ranked (exact ID, ID match, allowlisted, active, shorter ID first) and
    include name, price per million tokens, context limit, tool support and
    reasoning variants (pass one as "provider/model#variant"). "allowed"
    says whether run_agent may use it now. With no match, did_you_mean lists
    close IDs. Optional provider narrows to one provider ID such as
    "opencode-go".
    """
    if not query.strip():
        return json.dumps({"ok": False, "error": "query must not be empty"})
    try:
        found = await controller.find_models(
            query,
            provider=provider,
            limit=min(max(1, limit), MAX_FOUND_MODELS),
        )
    except Exception as exc:  # noqa: BLE001 - report catalogue failure to caller
        return json.dumps(
            {"ok": False, "error": f"catalogue unavailable: {type(exc).__name__}"}
        )
    return json.dumps(
        {
            "ok": True,
            "default_model": controller.model_policy.default,
            "model_access": controller.model_policy.model_access,
            **found,
        }
    )


@mcp.tool()
async def check_quota(model: str = "") -> str:
    """Check whether a model's quota allows new runs, before starting any.

    Without ``model`` it checks the default one. ``status`` is ``available``,
    ``used_up`` (with ``available_at`` and the fallback ``alternatives`` that
    still work), ``not_reported`` (a free model or another provider) or
    ``unknown``. ``quota`` gives the figures of the subscription named in
    ``quota_of`` (OpenCode Go, or Codex for its models): how much of each
    period's allowance is used, and when it resets. All runs share it, so look
    before starting a batch or a long run. The figures can be up to 30 seconds
    old.
    """
    try:
        # As at a launch, so that this never clears what a launch refuses.
        wanted = await controller.select_model(model.strip() or None)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    free: frozenset[str] | None = None
    try:
        catalogue = await controller.model_catalogue()
        free = await controller.free_models()
    except Exception as exc:  # noqa: BLE001 - the quota is worth having without prices
        logging.getLogger(__name__).warning(
            "model prices unavailable: %s", type(exc).__name__
        )
    else:
        if (name := wanted.partition("#")[0]) not in catalogue:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"there is no enabled model {name}; "
                    "look it up with find_models",
                }
            )
    quota: tuple[QuotaWindow, ...] | QuotaUnavailableError
    try:
        quota = await (
            controller.codex_quota()
            if is_codex_model(wanted)
            else controller.go_quota()
        )
    except QuotaUnavailableError as exc:
        quota = exc
    report = quota_report(
        wanted,
        quota,
        free_models=free,
        fallbacks=controller.model_policy.fallbacks,
    )
    return json.dumps({"ok": True, **report})


@mcp.tool()
async def configure_models(  # noqa: PLR0913 - each policy field is optional
    allowed_models: list[str] | None = None,
    default_model: str | None = None,
    fallback_models: list[str] | None = None,
    expected_revision: int | None = None,
    *,
    add_models: list[str] | None = None,
    remove_models: list[str] | None = None,
    model_access: str | None = None,
) -> str:
    """Persist the default, curated allowlist, fallbacks and access mode.

    allowed_models replaces the curated list; add_models/remove_models edit
    it in place. The default and fallbacks must be on the curated list.
    model_access="catalogue" also permits any enabled model reported by a
    connected OpenCode provider; "allowlist" permits only the curated list.
    Any trusted MCP client can change this shared instance's policy; an
    optional host-configured model ceiling cannot be widened. Pass
    expected_revision from list_models to avoid overwriting a concurrent
    orchestrator's update. Use find_models to discover exact IDs.
    """
    try:
        result = controller.model_policy.configure(
            allowed_models=allowed_models,
            add_models=add_models,
            remove_models=remove_models,
            default_model=default_model,
            fallback_models=fallback_models,
            model_access=model_access,
            expected_revision=expected_revision,
        )
    except (ValueError, TypeError) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result})


@mcp.tool()
async def switch_agent_model(run_id: str, model: str) -> str:
    """Switch an existing session's model for subsequent provider turns.

    This does not cancel an in-flight turn or automatically replay a failed
    prompt. If the previous model hangs, use message_agent with
    delivery="interrupt" after the switch, or start a fresh allowed model.
    """
    return json.dumps(await _operations().switch_model(run_id, model))


@mcp.tool()
async def run_agent(  # noqa: PLR0913 - explicit MCP tool arguments
    task: str,
    path: str,
    agent: str = "plan",
    wait_s: float = DEFAULT_WAIT_S,
    model: str | None = None,
    *,
    until: WaitUntil = "activity",
    subagents: str = "inherit",
    fallback_models: str | None = None,
    title: str | None = None,
) -> str:
    """Start a durable agent run and wait briefly for useful progress.

    Give each run a ``title`` of a few words saying what it is for: people see it
    on the dashboard, and list_runs returns it. Without one, the first line of
    the task is used.

    Returns JSON with a stable ``run_id``. If the agent completes within ``wait_s``
    (default 42s, max 50s), the response includes ``output_text``. Otherwise it
    returns ``status=running`` plus recent activity and a cursor. The run continues
    independently after this MCP call returns. Set ``until="attention"`` to
    wait for an outcome or a decision without returning for routine activity.
    Use ``wait_agent`` with the same run ID when the result matters.
    ``status=needs_permission`` (answer with ``respond_agent``) or
    ``status=needs_input`` (the agent asked a question, listed in
    ``pending_inputs``; answer with ``answer_agent``) means the run is blocked
    until someone replies.

    ``subagents`` decides whether the agent may start subagents (OpenCode's
    subagent tool): ``inherit`` keeps its profile's rules (a read-only
    managed profile may start only ``explore``), ``none`` forbids
    them, ``ask`` makes each one a permission request, ``all`` allows any, and
    comma-separated names (``"explore,general"``) allow only those. Change it
    later with set_agent_subagents.

    A ``codex/...`` model runs in Codex: ``agent`` must be ``plan`` (read-only)
    or ``build``, ``subagents`` can only be forbidden, and fallback models must
    be Codex's too.

    ``fallback_models`` (comma-separated allowed model IDs, or ``none``)
    replaces the service's fallback chain for this run. A run switches model
    when retries of a passing error run out, or at once on a used-up quota
    (then to a free model or another provider's) or an unroutable model (then
    to another provider's); at most twice.
    """
    try:
        setting = normalise_subagents(subagents)
        chain = _parse_fallbacks(fallback_models)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    try:
        workdir = await asyncio.to_thread(_resolve_workdir, path)
    except WorkdirResolutionError as exc:
        result: dict[str, object] = {"ok": False, "code": exc.code, "error": str(exc)}
        if exc.candidates:
            result["candidates"] = exc.candidates
        return json.dumps(result)
    if not task or not task.strip():
        return json.dumps({"ok": False, "error": "task must be a non-empty string"})
    profile_use = None
    try:
        if agent.startswith("mcp-"):
            profile_use = await asyncio.to_thread(PROFILE_STORE.reserve_use, agent)
        if setting == "inherit" and profile_use is not None and profile_use.read_only:
            # Profile files written before read-only profiles denied subagents
            # lack those rules; keep every read-only profile read-only.
            setting = READ_ONLY_SUBAGENTS
        selected = await _effective_model_for_agent(agent, model, workdir)
        result = await controller.start(
            task.strip(),
            workdir,
            agent,
            _bounded_wait(wait_s),
            model=selected,
            profile_use=profile_use,
            until=until,
            subagents=setting,
            fallback_models=chain,
            title=title,
        )
    except Exception as exc:  # noqa: BLE001 - MCP boundary returns structured backend errors
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        if profile_use is not None and not profile_use.creation_attempted:
            # No native create request was attempted. This reservation can be
            # released even if the initiating MCP client disconnected.
            await controller.release_unattached_profile(profile_use)
    return json.dumps(result)


@mcp.tool()
async def list_runs(
    status: RunPhase | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> str:
    """List recoverable runs. Prefer a status filter or a bounded page.

    Set limit (1-200) or filter by status, and pass next_cursor back as cursor
    with the same status filter for the next page. No arguments returns the
    full inventory for compatibility with older clients.
    """
    if status is None and limit is None and cursor is None:
        return json.dumps({"ok": True, "runs": controller.list_runs()})
    page_size = DEFAULT_RUN_PAGE_SIZE if limit is None else limit
    if not 1 <= page_size <= MAX_RUN_PAGE_SIZE:
        return json.dumps(
            {"ok": False, "error": f"limit must be between 1 and {MAX_RUN_PAGE_SIZE}"}
        )
    before = None
    if cursor is not None:
        timestamp, _, run_id = cursor.partition(":")
        try:
            created_at = float(timestamp)
        except ValueError:
            created_at = math.nan
        if not math.isfinite(created_at) or not run_id:
            return json.dumps({"ok": False, "error": "invalid list_runs cursor"})
        before = (created_at, run_id)
    runs = controller.list_runs(status=status, before=before, limit=page_size + 1)
    next_cursor = None
    if len(runs) > page_size:
        runs.pop()
        last = runs[-1]
        next_cursor = f"{last['created_at']}:{last['run_id']}"
    return json.dumps({"ok": True, "runs": runs, "next_cursor": next_cursor})


@mcp.tool()
async def recover_run(run_id: str) -> str:
    """Reload a previously known run from durable state and refresh its status."""
    try:
        result = await controller.wait(run_id.strip(), wait_seconds=0, cursor=0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return json.dumps(result)


@mcp.tool()
async def get_agent_output(
    run_id: str, offset: int = 0, limit_chars: int = 50000
) -> str:
    """Retrieve a bounded output slice, including results from earlier calls."""
    try:
        result = controller.get_output(run_id.strip(), offset=offset, limit=limit_chars)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return json.dumps(result)


@mcp.tool()
async def wait_agent(
    run_id: str,
    wait_s: float = DEFAULT_WAIT_S,
    cursor: int | None = None,
    *,
    until: WaitUntil = "activity",
) -> str:
    """Wait for an existing run. Prefer until="attention" to save model calls.

    Attention mode waits for a decision (such as a permission or question),
    a run outcome, or the caller's deadline. Activity mode (the compatibility
    default) also returns for new progress. Both default to 42 seconds;
    attention mode can be longer if your client timeout permits it. Keep the
    returned cursor. A zero-second attention wait reads saved state without
    refreshing it; a zero-second activity wait requests an immediate refresh.
    """
    maximum = MAX_ATTENTION_WAIT_S if until == "attention" else MAX_WAIT_S
    try:
        result = await controller.wait(
            run_id.strip(),
            wait_seconds=_bounded_wait(wait_s, maximum=maximum),
            cursor=cursor,
            until=until,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return json.dumps(result)


@mcp.tool()
async def message_agent(
    run_id: str,
    message: str,
    delivery: str = "queue",
) -> str:
    """Send additional instructions to a durable agent run.

    ``queue`` appends a new turn after the current one. ``interrupt`` aborts the
    current turn and then sends the new instruction. ``steer`` uses the native
    OpenCode v2 steering delivery for live context injection.
    """
    return json.dumps(await _operations().message(run_id, message, delivery))


@mcp.tool()
async def respond_agent(
    run_id: str,
    request_id: str,
    response: str,
) -> str:
    """Answer an OpenCode permission request surfaced by a run.

    ``response`` must be ``once``, ``always``, or ``reject``.
    """
    return json.dumps(await _operations().respond(run_id, request_id, response))


@mcp.tool()
async def answer_agent(
    run_id: str,
    input_id: str,
    answers: dict[str, str | list[str] | bool | int | float] | None = None,
    *,
    dismiss: bool = False,
    message: str | None = None,
) -> str:
    """Answer, or dismiss, a question that a run with ``status=needs_input`` waits on.

    ``input_id`` is an ``id`` from the run's ``pending_inputs``. Each entry has
    a ``kind`` (``question`` from the agent, ``mcp-elicitation`` from an MCP
    server), a ``title`` and ``fields``. Key ``answers`` by field ``key``
    (``q0``, ``q1``...): for ``string`` fields an option ``value`` or, when the
    field has ``custom: true``, your own text; for ``multiselect`` a list of
    those; ``true``/``false`` for ``boolean``; a number for ``integer`` and
    ``number``; ``true`` for an ``external`` field once its ``url`` has been
    dealt with. Fields left out stay unanswered. OpenCode checks the answer
    and its reason is returned if it does not fit.

    ``dismiss=true`` declines without answering; the agent is told ``message``,
    by default "Nobody will answer this question. Make reasonable assumptions,
    state them in your reply, and continue." Each input can be settled once:
    an input already answered elsewhere is reported as settled, and a second
    answer while one is in flight is refused. The run then resumes; continue
    with ``wait_agent``.
    """
    return json.dumps(
        await _operations().answer(
            run_id, input_id, answers, dismiss=dismiss, message=message
        )
    )


@mcp.tool()
async def cancel_agent(run_id: str) -> str:
    """Attempt to stop a run, its child sessions and owned OpenCode jobs."""
    return json.dumps(await _operations().cancel(run_id))


@mcp.tool()
async def set_agent_subagents(run_id: str, subagents: str) -> str:
    """Change whether a run may start subagents, from the agent's next turn.

    Same values as run_agent's ``subagents``. Subagents already working carry
    on. After allowing them again, say so in your next message: an agent
    tends to trust its own earlier finding that it had no subagent tool.
    """
    return json.dumps(await _operations().set_subagents(run_id, subagents))


@mcp.tool()
async def configure_service(
    max_concurrent_runs: int | None = None,
    compaction_model: str | None = None,
    stall_minutes: int | None = None,
    opencode_database: str | None = None,
    *,
    codex: bool | None = None,
) -> str:
    """Read or change service settings; omit every argument to read them.

    ``max_concurrent_runs`` limits how many runs may be active at once (1 to
    500). Lowering it stops no run: new launches are refused until enough
    runs finish. The dashboard changes the same setting.

    ``compaction_model`` chooses who writes a run's summary when OpenCode
    compacts its history: ``session`` (default) uses the run's own model,
    which always fits its history; ``opencode`` keeps OpenCode's own
    configuration; a model ID uses that model for every run. A compaction
    model with a smaller context window than the run's model makes runs
    compact again and again. Applies from the next service restart, and only
    to this service's OpenCode server.

    ``stall_minutes`` (default 15, 0 turns it off): a busy run that shows no
    progress for this long, with no tool, subagent or background job still
    working, is interrupted and asked to continue, at most twice; a run still
    silent after that is flagged ``stalled``.

    ``opencode_database``: ``shared`` (default) keeps runs in the database the
    OpenCode desktop app and CLI use; ``separate`` gives this service its own,
    so other OpenCode servers cannot lock its runs out. The separate one needs
    its own provider sign-ins (the result says how). Applies from the next
    service restart; existing runs stay behind, readable but not continuable.

    ``codex`` (default false): offer the models of the Codex CLI installed
    here, as ``codex/<model>#<effort>``. Runs on them use the account Codex is
    signed in to. Applies at once; the models still need to be allowed with
    configure_models.

    Settings are saved and outlast restarts.
    """
    operations = _operations()
    result: dict[str, Any] = {"ok": True}
    if max_concurrent_runs is not None:
        result = await operations.set_run_limit(max_concurrent_runs)
    if result.get("ok") and compaction_model is not None:
        result = await operations.set_compaction_model(compaction_model)
    if result.get("ok") and stall_minutes is not None:
        result = await operations.set_stall_minutes(stall_minutes)
    if result.get("ok") and opencode_database is not None:
        result = await operations.set_opencode_database(opencode_database)
    if result.get("ok") and codex is not None:
        result = await operations.set_codex(codex)
    if result.get("ok"):
        result = {**result, **controller.service_settings()}
    return json.dumps(result)


@mcp.tool()
async def open_dashboard() -> str:
    """Return a link that signs a browser on this machine into the dashboard.

    The link works once and replaces any earlier one; ask again for another.
    Give it to the user to click, or open it in a browser on this machine.
    """
    dashboard = _dashboard
    if dashboard is None:
        return json.dumps(
            {
                "ok": False,
                "error": "the dashboard is off; set "
                "OPENCODE_SUBAGENTS_DASHBOARD_PORT and restart the service",
            }
        )
    try:
        link = await asyncio.to_thread(dashboard.keeper.issue_link)
    except OSError as exc:
        return json.dumps({"ok": False, "error": f"could not issue a link: {exc}"})
    return json.dumps(
        {
            "ok": True,
            "login_url": link,
            "dashboard_url": dashboard.url,
            "note": "Works once, in a browser on this machine.",
        }
    )


@mcp.tool()
async def delete_agent(run_id: str) -> str:
    """Permanently delete a stopped run and everything OpenCode kept for it.

    Removes its OpenCode session and child sessions (messages, tool output,
    history) and then its run record. Cannot be undone. Refused while the run
    is active (cancel it first), or when OpenCode cannot confirm that its
    sessions are idle, owned by this run alone and free of pending work; a
    refused deletion changes nothing and can be repeated.
    """
    return json.dumps(await _operations().delete(run_id))


def _parse_fallbacks(value: str | None) -> tuple[str, ...] | None:
    """Read run_agent's fallback_models: None follows the service's chain."""
    if value is None:
        return None
    text = value.strip()
    if text.lower() in {"", "default", "service"}:
        return None
    if text.lower() == "none":
        return ()
    return tuple(
        validate_model(item.strip()) for item in text.split(",") if item.strip()
    )


def _read_opencode_config() -> dict[str, Any]:
    for path in (OPENCODE_CONFIG, OPENCODE_CONFIG_JSONC):
        try:
            return _as_mapping(json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return {}


def _read_agent_markdown_files() -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for agent_dir in OPENCODE_AGENT_DIRS:
        if not agent_dir.is_dir():
            continue
        for md in sorted(agent_dir.glob("*.md")):
            if md.stem in found:
                continue
            text = md.read_text(encoding="utf-8", errors="replace")
            meta: dict[str, str] = {}
            if text.startswith("---"):
                end = text.find("---", 3)
                if end != -1:
                    for line in text[3:end].splitlines():
                        if ":" in line:
                            k, v = line.split(":", 1)
                            meta[k.strip()] = v.strip().strip("\"'")
            found[md.stem] = meta
    return found


def _model_ref_to_str(raw: Any) -> str | None:  # noqa: ANN401
    entry = _as_mapping(raw)
    provider = entry.get("providerID")
    model_id = entry.get("id")
    if not isinstance(provider, str) or not isinstance(model_id, str):
        return None
    variant = entry.get("variant")
    base = f"{provider}/{model_id}"
    if isinstance(variant, str) and variant and variant != "default":
        return f"{base}#{variant}"
    return base


def _file_agents_snapshot() -> dict[str, Any]:
    """Build the legacy file-based agent listing (v1 + v2 config shapes)."""
    cfg = _read_opencode_config()
    default_model = cfg.get("model")
    small_model = cfg.get("small_model")
    cfg_agents: dict[str, Any] = {}
    for key in ("agents", "agent", "mode"):
        cfg_agents.update(_as_mapping(cfg.get(key, {})))
    md_agents = _read_agent_markdown_files()

    # Built-in modes for agents not carrying an explicit mode in config.
    builtin_mode = {
        "build": "primary",
        "plan": "primary",
        "compaction": "primary",
        "summary": "primary",
        "title": "primary",
        "general": "subagent",
        "explore": "subagent",
        "researcher": "subagent",
        "scout": "subagent",
    }

    names = ["build", "plan", "general", "explore", "compaction", "summary", "title"]
    for name in list(cfg_agents) + list(md_agents):
        if name not in names:
            names.append(name)

    agents: list[dict[str, Any]] = []
    for name in names:
        entry = _as_mapping(cfg_agents.get(name, {}))
        md = md_agents.get(name, {})
        mode = entry.get("mode") or md.get("mode") or builtin_mode.get(name, "subagent")
        # `model` may be a v2 Model.Ref object; normalize to provider/model[#variant].
        model_value = entry.get("model") or md.get("model") or default_model
        if isinstance(model_value, dict):
            model_value = _model_ref_to_str(model_value) or default_model
        if name == "title" and not model_value:
            model_value = small_model
        agents.append(
            {
                "name": name,
                "mode": mode,
                "model": model_value,
                "description": entry.get("description") or md.get("description") or "",
            },
        )
    title_model = _as_mapping(cfg_agents.get("title", {})).get("model") or small_model
    if isinstance(title_model, dict):
        title_model = _model_ref_to_str(title_model) or small_model
    return {
        "default_model": default_model,
        "small_model": small_model,
        "title_model": title_model,
        "agents": agents,
    }


@mcp.tool()
async def list_agents(path: str = "") -> str:
    """List native OpenCode profiles with configured/effective models.

    Primary agents can be passed to run_agent. Subagent-mode profiles are
    internal and cannot be launched directly. Unapproved models are shown
    but marked launchable=false; use configure_models if appropriate.
    """
    try:
        workdir = await asyncio.to_thread(_resolve_workdir, path) if path else None
    except WorkdirResolutionError as exc:
        return json.dumps({"ok": False, "error": str(exc), "code": exc.code})
    agents, source = await _agent_profiles(workdir)
    managed = {
        str(item["name"]) for item in await asyncio.to_thread(PROFILE_STORE.list)
    }
    catalogue = None
    policy = controller.model_policy
    if policy.model_access == "catalogue" or any(
        policy.needs_catalogue(str(item.get("model") or policy.default))
        for item in agents
    ):
        try:
            catalogue = await controller.model_catalogue()
        except Exception:  # noqa: BLE001 - listing still works offline
            catalogue = None
    return json.dumps(
        {
            "default_model": controller.model_policy.default,
            "model_access": controller.model_policy.model_access,
            "allowed_models": list(controller.model_policy.allowed),
            "agents": [
                _decorate_agent(item, managed, source, workdir, catalogue)
                for item in agents
            ],
            "source": source,
        }
    )


@mcp.tool()
async def list_profiles() -> str:
    """List reusable profiles owned by this MCP, not unmanaged OpenCode files."""
    try:
        managed = await asyncio.to_thread(PROFILE_STORE.list)
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, "profiles": managed})


@mcp.tool()
async def get_profile(name: str) -> str:
    """Read a managed profile's instructions and revision before editing."""
    try:
        profile = await asyncio.to_thread(PROFILE_STORE.get, name)
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **profile})


@mcp.tool()
async def create_profile(  # noqa: PLR0913 - explicit profile fields
    name: str,
    description: str,
    instructions: str,
    *,
    model: str | None = None,
    read_only: bool = True,
    steps: int = 80,
    mcp: list[str] | None = None,
) -> str:
    """Create a reusable primary agent in mcp-*.md, never overwrite native profiles.

    Read-only is the default: the profile can read and search files and the
    web, ask questions and start OpenCode's read-only explore subagent, and
    nothing else. Set read_only=false explicitly for implementation profiles.
    Optional model must be allowed, or omit it to inherit the configured
    runtime default at each launch.

    ``mcp`` names the MCP tools the profile may use, as "server" (all its
    tools) or "server/tool", where the tool may contain *, for example
    ["tracker/get_task", "tracker/list_*"]. Server names are those in
    OpenCode's configuration. The agent looks the tools up when it needs them,
    so many of them do not fill its context. A read-only profile has none by
    default and needs its tools named: choose only ones that change nothing.
    With read_only=false, omit mcp for every server, or pass [] for none; any
    list then also allows files outside the work folder, even if OpenCode's
    configuration restricts external_directory.
    """
    if not PROFILE_MUTATIONS_ENABLED:
        return json.dumps(
            {
                "ok": False,
                "error": "profile mutations disabled during staged rollout",
            }
        )
    try:
        selected = await controller.select_model(model) if model else None
        result = await asyncio.to_thread(
            PROFILE_STORE.create,
            name,
            description,
            instructions,
            model=selected,
            read_only=read_only,
            steps=steps,
            mcp=mcp,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result, **await _mcp_warning(result["mcp"])})


async def _mcp_warning(access: Sequence[str] | None) -> dict[str, str]:
    """Say so when a profile names an MCP server that OpenCode cannot offer.

    It is no error: the server may belong to one project, or be off for now.
    """
    names = mcp_servers(access)
    if not names:
        return {}
    try:
        known = await controller.mcp_servers(names)
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
        return {"warning": f"could not check the MCP servers: {str(exc)[:200]}"}
    problems = [
        f"{name} is {known[name]}" if name in known else f"no server is named {name}"
        for name in names
        if known.get(name) != "connected"
    ]
    problems += [
        f"rules for {name} can also match tools of {other}"
        for name in names
        for other in known
        if other not in names and shares_prefix(name, other)
    ]
    if not problems:
        return {}
    return {
        "warning": f"{'; '.join(problems)}. OpenCode's MCP servers: "
        f"{', '.join(sorted(known)) or 'none'}"
    }


@mcp.tool()
async def update_profile(  # noqa: PLR0913 - explicit optional profile fields
    name: str,
    expected_revision: int,
    *,
    description: str | None = None,
    instructions: str | None = None,
    model: str | None = None,
    clear_model: bool = False,
    read_only: bool | None = None,
    steps: int | None = None,
    mcp: list[str] | None = None,
) -> str:
    """Update an MCP-owned profile only at its expected revision.

    Omitted fields are preserved; clear_model=true removes the per-profile
    override and returns the profile to runtime-default model selection.
    ``mcp`` replaces the MCP tools the profile may use (see create_profile):
    [] for none, or ["*"] for every server, which needs read_only=false.
    Existing native or externally edited profiles cannot be overwritten.
    """
    if not PROFILE_MUTATIONS_ENABLED:
        return json.dumps(
            {
                "ok": False,
                "error": "profile mutations disabled during staged rollout",
            }
        )
    try:
        selected = await controller.select_model(model) if model else None
        result = await asyncio.to_thread(
            PROFILE_STORE.update,
            name,
            expected_revision=expected_revision,
            description=description,
            instructions=instructions,
            model=selected,
            clear_model=clear_model,
            read_only=read_only,
            steps=steps,
            mcp=mcp,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result, **await _mcp_warning(result["mcp"])})


@mcp.tool()
async def list_profile_uses(name: str = "") -> str:
    """Inspect unresolved profile reservations across MCP deployments.

    Reservations survive process crashes. Never infer that an unknown or
    interrupted native session has stopped just because a PID disappeared.
    """
    try:
        records = await asyncio.to_thread(PROFILE_STORE.list_uses, name.strip() or None)
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, "uses": records})


@mcp.tool()
async def reconcile_profile_uses(name: str = "") -> str:
    """Reclaim reservations only when persisted matching runs are terminal.

    This is safe after a process crash between saving a completed run and
    releasing its profile reservation. It cannot automatically clear a
    reservation whose native session is unknown or still interrupted.
    """
    try:
        result = await asyncio.to_thread(
            PROFILE_STORE.reconcile_uses, name.strip() or None
        )
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result})


@mcp.tool()
async def administrative_release_profile_use(  # noqa: PLR0913 - required confirmations
    token: str,
    name: str,
    observed_session_id: str,
    reason: str,
    reviewer: str,
    *,
    verified_native_idle: bool = False,
    confirm: bool = False,
) -> str:
    """Audited emergency release of an abandoned profile-use reservation.

    Disabled unless the host operator explicitly sets
    OPENCODE_SUBAGENTS_ALLOW_FORCED_PROFILE_RELEASE=1.
    Confirm by inspecting list_profile_uses; pass the exact token, profile,
    observed native session ID (empty when unbound), and a named reviewer.
    The reviewer must independently verify OpenCode is not executing any
    root or child session and accept the consequences of a missed session.
    This tool cannot automatically prove absence across all OpenCode daemons,
    so never use it as ordinary stale-record cleanup.
    """
    if not PROFILE_ADMIN_RELEASE_ENABLED:
        return json.dumps(
            {"ok": False, "error": "administrative release disabled by host"}
        )
    if confirm is not True or verified_native_idle is not True:
        return json.dumps(
            {
                "ok": False,
                "error": "explicit confirmation and verified_native_idle=true required",
            }
        )
    try:
        result = await asyncio.to_thread(
            PROFILE_STORE.administrative_release,
            token,
            name,
            observed_session_id.strip() or None,
            reason,
            reviewer,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result})


@mcp.tool()
async def list_profile_release_audit(limit: int = 100) -> str:
    """Read the durable audit trail for explicit profile-use overrides."""
    try:
        rows = await asyncio.to_thread(PROFILE_STORE.release_audit, limit)
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, "releases": rows})


@mcp.tool()
async def delete_profile(
    name: str, expected_revision: int, *, confirm: bool = False
) -> str:
    """Delete only an MCP-owned profile with explicit confirmation and revision.

    Refuses deletion while an MCP run using the profile is active. This
    removes only the reusable Markdown profile, never agent runs or outputs.
    """
    if not PROFILE_MUTATIONS_ENABLED:
        return json.dumps(
            {
                "ok": False,
                "error": "profile mutations disabled during staged rollout",
            }
        )
    identifier = name if name.startswith("mcp-") else f"mcp-{name}"
    if controller.has_active_profile(identifier):
        return json.dumps(
            {"ok": False, "error": "profile is in use by an active MCP run"}
        )
    try:
        result = await asyncio.to_thread(
            PROFILE_STORE.delete,
            identifier,
            expected_revision=expected_revision,
            confirm=confirm,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        PermissionError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result})


class _HttpServer(uvicorn.Server):
    """An HTTP server that stops although clients keep streams open.

    An MCP client may hold a stream of change notices open for as long as it is
    connected. uvicorn by default waits for that without limit, and the clean-up
    in ``_controller_lifespan`` runs only after the wait.
    """

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Let waiting tool calls answer before their connections are closed."""
        controller.begin_closing()
        await super().shutdown(sockets)


def _refresh_profiles() -> None:
    """Give profiles written by an earlier version this version's rules."""
    if not PROFILE_MUTATIONS_ENABLED:
        return
    log = logging.getLogger(__name__)
    try:
        result = PROFILE_STORE.refresh()
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
        log.warning("Could not refresh the managed profiles: %s", exc)
        return
    for outcome, names in result.items():
        if names:
            log.warning("Managed profiles %s: %s", outcome, ", ".join(names))


def serve(transport: str, host: str = "127.0.0.1", port: int = 8090) -> None:
    """Run the MCP server on the selected transport until it is stopped."""
    global _mcp_url  # noqa: PLW0603 - one address per service process
    _refresh_profiles()

    if transport == "streamable-http":
        shown = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host  # noqa: S104
        _mcp_url = f"http://{f'[{shown}]' if ':' in shown else shown}:{port}/mcp"
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "sse":
        mcp.run(transport="sse", host=host, port=port)
    else:
        # Stateless single-exchange HTTP: matches spec 2026-07-28 core and
        # works behind round-robin gateways / ChatGPT connectors.
        config = uvicorn.Config(
            mcp.streamable_http_app(stateless_http=True, host=host),
            host=host,
            port=port,
            log_level=mcp.settings.log_level.lower(),
            timeout_graceful_shutdown=_DRAIN_TIMEOUT_S,
        )
        asyncio.run(_HttpServer(config).serve())
