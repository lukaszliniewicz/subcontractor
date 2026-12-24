"""Set Subcontractor up as a background service, and check that it works."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from subcontractor.opencode_binary import find_opencode
from subcontractor.service_client import (
    call,
    is_subcontractor,
    port_in_use,
    service_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

UNIT_NAME = "subcontractor.service"
FREE_PROVIDER = "opencode"
FREE_MODEL_TERMS = "https://opencode.ai/docs/console/models/#privacy"
# Free models that OpenCode's documentation lists as keeping no data and not
# training on it (read on 24 December 2026). They come first, and only they
# become fallbacks: a run must not move to a model with other terms unasked.
NO_RETENTION_FREE_MODELS = (
    "opencode/deepseek-v4.1-flash-free",
    "opencode/hy4-flash-free",
)
_START_TIMEOUT_S = 45
_TRIAL_WAIT_S = 45


class SetupError(RuntimeError):
    """Setup cannot go on; the message says what to do."""


@dataclass(frozen=True)
class Options:
    """What the operator asked for."""

    port: int
    dashboard_port: int
    model: str | None = None
    trial: bool = True


def unit_path() -> Path:
    """Where the systemd user unit belongs."""
    config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(config) if config else Path.home() / ".config"
    return base / "systemd" / "user" / UNIT_NAME


def _quoted(value: str) -> str:
    """Quote a value for a unit file, where %, $, quotes and backslashes count."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def own_command() -> list[str]:
    """Return the command that starts this program, as it will be found later."""
    if any(part.startswith("archive-v") for part in Path(sys.prefix).parts):
        message = (
            "this copy runs from uv's cache (uvx), which may be cleared at any time. "
            "Install it first: uv tool install "
            "git+https://github.com/lukaszliniewicz/subcontractor"
        )
        raise SetupError(message)
    started_as = Path(sys.argv[0])
    if started_as.name == "subcontractor" and started_as.is_file():
        # Not resolved: the link outlives an upgrade, its target may not.
        return [str(started_as.absolute())]
    return [sys.executable, "-m", "subcontractor"]


def unit_text(command: Iterable[str], opencode: str, options: Options) -> str:
    """Write the systemd user unit."""
    start = " ".join(
        _quoted(part).replace("$", "$$")
        for part in (
            *command,
            "serve",
            "--port",
            str(options.port),
            "--dashboard-port",
            str(options.dashboard_port),
        )
    )
    path = _quoted(f"PATH={os.environ.get('PATH', os.defpath)}")
    binary = _quoted(f"OPENCODE_SUBAGENTS_BIN={opencode}")
    return f"""\
# Written by 'subcontractor setup', which replaces it when run again.
# Keep settings of your own in: systemctl --user edit subcontractor
[Unit]
Description=Subcontractor: hands work to coding agents over MCP
After=network-online.target

[Service]
ExecStart={start}
# The PATH of the shell that ran setup, so that agents find your tools.
Environment={path}
Environment={binary}
UMask=0077
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def _systemctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed program, own arguments
        ["systemctl", "--user", *arguments],  # noqa: S607 - from the user's PATH
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def has_user_services() -> bool:
    """Whether this machine runs systemd services for the user."""
    if shutil.which("systemctl") is None:
        return False
    return _systemctl("show-environment").returncode == 0


def _change_service(*arguments: str) -> None:
    done = _systemctl(*arguments)
    if done.returncode != 0:
        message = f"systemctl --user {' '.join(arguments)}: {done.stderr.strip()}"
        raise SetupError(message)


async def _refuse_while_busy(url: str) -> None:
    """A restart interrupts running agents, so it is not done under them."""
    busy = 0
    for status in ("running", "needs_permission", "needs_input"):
        reply = await call(url, "list_runs", status=status, limit=50)
        busy += len(reply.get("runs", []))
    if busy:
        message = (
            f"{busy} run(s) are still active, and setting up again restarts the "
            "service. Wait for them or cancel them first."
        )
        raise SetupError(message)


async def _wait_until_up(url: str) -> None:
    deadline = time.monotonic() + _START_TIMEOUT_S
    while time.monotonic() < deadline:
        if await is_subcontractor(url):
            return
        await asyncio.sleep(0.5)
    message = (
        "the service did not come up. Its log: journalctl --user -u subcontractor -n 30"
    )
    raise SetupError(message)


async def _install_service(options: Options, say: Callable[[str], None]) -> None:
    """Write, enable and start the service."""
    binary, version = await asyncio.to_thread(find_opencode)
    say(f"OpenCode {version}: {binary}")
    text = unit_text(own_command(), binary, options)
    target = unit_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    _change_service("daemon-reload")
    _change_service("enable", UNIT_NAME)
    _change_service("restart", UNIT_NAME)
    await _wait_until_up(service_url(options.port))
    say(f"Service: installed and started ({UNIT_NAME})")


def free_choices(models: Iterable[dict[str, Any]]) -> list[str]:
    """Order the free models that can do agent work, the safest terms first."""
    usable: list[tuple[int, str, str]] = []
    for entry in models:
        name = str(entry.get("model", ""))
        cost = cast("dict[str, Any]", entry.get("cost_per_mtok") or {})
        if (
            entry.get("enabled")
            and entry.get("allowed")
            and entry.get("tools")
            and name.partition("/")[0] == FREE_PROVIDER
            and cost.get("input") == 0
            and cost.get("output") == 0
        ):
            rank = (
                NO_RETENTION_FREE_MODELS.index(name)
                if name in NO_RETENTION_FREE_MODELS
                else len(NO_RETENTION_FREE_MODELS)
            )
            usable.append((rank, str(entry.get("released") or ""), name))
    newest_first = sorted(usable, key=lambda item: item[1], reverse=True)
    return [name for _, _, name in sorted(newest_first, key=lambda item: item[0])]


async def _set_default(url: str, model: str, fallbacks: list[str]) -> None:
    reply = await call(
        url,
        "configure_models",
        allowed_models=[model, *fallbacks],
        default_model=model,
        fallback_models=fallbacks,
    )
    if not reply.get("ok"):
        message = f"the default model could not be set: {reply.get('error')}"
        raise SetupError(message)


async def _choose_model(
    url: str, options: Options, say: Callable[[str], None]
) -> dict[str, Any]:
    """Make sure the default model is one that can be used here."""
    report = await call(url, "doctor")
    if not report.get("ok"):
        reasons = "; ".join(report.get("problems") or []) or report.get("api_error")
        message = f"the service runs, but OpenCode does not: {reasons}"
        raise SetupError(message)
    if options.model:
        listed = await call(url, "find_models", query=options.model)
        base = options.model.partition("#")[0]
        found = [str(entry["model"]) for entry in listed.get("models", [])]
        if base not in found:
            near = ", ".join(found[:3] or listed.get("did_you_mean") or [])
            message = f"no connected provider offers {options.model}" + (
                f"; did you mean {near}?" if near else ""
            )
            raise SetupError(message)
        await _set_default(url, options.model, [])
        say(f"Default model: {options.model}")
    elif report.get("model_available") is False:
        listed = await call(
            url,
            "list_models",
            provider=FREE_PROVIDER,
            include_available=True,
            detail=True,
        )
        choices = free_choices(listed.get("available", []))
        if not choices:
            message = (
                "no model can be used yet. Sign in to a provider with 'opencode auth "
                "login', then run 'subcontractor setup --model provider/model'"
            )
            raise SetupError(message)
        chosen = choices[0]
        await _set_default(
            url,
            chosen,
            [name for name in choices[1:] if name in NO_RETENTION_FREE_MODELS],
        )
        say(f"Default model: {chosen} (free, needs no account)")
        if chosen not in NO_RETENTION_FREE_MODELS:
            say("  Its provider may keep what you send or train on it.")
        say(f"  How free models treat your data: {FREE_MODEL_TERMS}")
        say("  To use another: subcontractor setup --model provider/model")
    else:
        say(f"Default model: {report.get('model')}")
    return report


async def _try_a_run(url: str, say: Callable[[str], None]) -> None:
    """Start one small run, so that the first real one does not disappoint."""
    with tempfile.TemporaryDirectory(prefix="subcontractor-") as folder:
        started = time.monotonic()
        reply = await call(
            url,
            "run_agent",
            task="Reply with the single word: ready",
            path=folder,
            agent="plan",
            wait_s=_TRIAL_WAIT_S,
            until="attention",
        )
        run_id = reply.get("run_id")
        if reply.get("status") == "completed":
            say(f"Test run: answered in {time.monotonic() - started:.0f} s")
            await call(url, "delete_agent", run_id=run_id)
            return
    reason = reply.get("error") or f"still {reply.get('status')} after a while"
    message = f"the test run did not finish: {reason}"
    raise SetupError(message)


def _say_how_to_connect(options: Options, say: Callable[[str], None]) -> None:
    url = service_url(options.port)
    say("")
    say("Connect your client:")
    claude = "claude mcp add --transport http --scope user subcontractor"
    say(f"  Claude Code   {claude} {url}")
    say(f"  Codex         codex mcp add subcontractor --url {url}")
    say(f"  Others        {url} (streamable HTTP, no sign-in)")
    if options.dashboard_port:
        say("")
        say("Open the dashboard:  subcontractor dashboard")


async def set_up(options: Options, say: Callable[[str], None]) -> None:
    """Install and start the service unless one runs, then check it."""
    url = service_url(options.port)
    running = await is_subcontractor(url)
    installed = unit_path().is_file()
    if running and not installed:
        say(f"Service: already running on port {options.port}, left as it is")
    elif not running and port_in_use(options.port):
        message = (
            f"another program uses port {options.port}. Choose one with --port, "
            "for example: subcontractor setup --port 8190"
        )
        raise SetupError(message)
    elif not has_user_services():
        message = (
            "this system has no systemd user services, so setup cannot install one. "
            "Keep 'subcontractor serve' running in a terminal or a service manager "
            "of your own, then run 'subcontractor setup' again to check it"
        )
        raise SetupError(message)
    else:
        if running:
            await _refuse_while_busy(url)
        await _install_service(options, say)
    await _choose_model(url, options, say)
    if options.trial:
        await _try_a_run(url, say)
    _say_how_to_connect(options, say)


def remove(say: Callable[[str], None]) -> None:
    """Stop the service and remove its unit; saved runs stay."""
    target = unit_path()
    if not target.is_file():
        message = f"no service was installed by setup ({target} does not exist)"
        raise SetupError(message)
    _change_service("disable", "--now", UNIT_NAME)
    target.unlink()
    _change_service("daemon-reload")
    say(f"Service: stopped and removed ({UNIT_NAME})")
    say("Saved runs and settings are still in ~/.local/state/opencode-subagents")
