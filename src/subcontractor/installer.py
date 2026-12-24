"""Set Subcontractor up as a background service, and check that it works."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from subcontractor import __version__
from subcontractor.opencode_binary import find_opencode
from subcontractor.quota import FREE_PROVIDER
from subcontractor.service_client import (
    DEFAULT_PORT,
    call,
    is_subcontractor,
    port_in_use,
    service_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

UNIT_NAME = "subcontractor.service"
FREE_MODEL_TERMS = "https://opencode.ai/docs/console/models/#privacy"
# Free models that OpenCode's documentation lists as keeping no data and not
# training on it (read on 24 December 2026). They come first, and only they
# become fallbacks: a run must not move to a model with other terms unasked.
NO_RETENTION_FREE_MODELS = (
    "opencode/deepseek-v4.1-flash-free",
    "opencode/hy4-flash-free",
)
# The first words of the unit, by which setup knows its own work again.
_UNIT_MARK = "# Written by 'subcontractor setup'"
_UNIT_PORTS_RE = re.compile(
    r'^ExecStart=.* "--port" "(\d+)" "--dashboard-port" "(\d+)"', re.MULTILINE
)
# A run in one of these states loses work when the service restarts.
_ACTIVE = ("running", "needs_permission", "needs_input", "cancel_unconfirmed")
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


def _refuse_foreign_unit() -> None:
    """Leave alone a service of the same name that someone wrote themselves."""
    target = unit_path()
    if target.is_file() and not target.read_text().startswith(_UNIT_MARK):
        message = (
            f"{target} was not written by setup, so it is left as it is. Move it "
            "away first if setup should manage the service"
        )
        raise SetupError(message)


def installed_ports() -> tuple[int, int] | None:
    """Ports of the service and dashboard that setup installed, if it did."""
    target = unit_path()
    if not target.is_file():
        return None
    text = target.read_text()
    ports = _UNIT_PORTS_RE.search(text)
    if ports is None or not text.startswith(_UNIT_MARK):
        return None
    return int(ports[1]), int(ports[2])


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
{_UNIT_MARK}, which replaces it when run again.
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


def _service_is_active() -> bool:
    """Whether systemd runs the installed service."""
    return (
        has_user_services()
        and _systemctl("is-active", "--quiet", UNIT_NAME).returncode == 0
    )


def _change_service(*arguments: str) -> None:
    done = _systemctl(*arguments)
    if done.returncode != 0:
        message = f"systemctl --user {' '.join(arguments)}: {done.stderr.strip()}"
        raise SetupError(message)


async def _refuse_while_busy(url: str) -> None:
    """A restart interrupts running agents, so it is not done under them."""
    busy = 0
    for status in _ACTIVE:
        reply = await call(url, "list_runs", status=status, limit=50)
        busy += len(reply.get("runs", []))
    if busy:
        message = (
            f"{busy} run(s) are still active, and setting up again restarts the "
            "service. Wait for them or cancel them first."
        )
        raise SetupError(message)


async def _refuse_unsafe_restart(installed: int, options: Options) -> None:
    """Look where the installed service is now, which may be another port."""
    if installed != options.port and await is_subcontractor(service_url(options.port)):
        message = (
            f"another Subcontractor already answers on port {options.port}, beside "
            f"the installed one on port {installed}. Choose another port"
        )
        raise SetupError(message)
    if await is_subcontractor(service_url(installed)):
        await _refuse_while_busy(service_url(installed))
    elif _service_is_active():
        message = (
            f"the installed service runs but does not answer on port {installed}, so "
            "setup cannot tell whether agents are at work. Stop it first: "
            "systemctl --user stop subcontractor"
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
    _refuse_foreign_unit()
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


async def _set_default(
    url: str, policy: dict[str, Any], model: str, fallbacks: list[str]
) -> None:
    """Save the default; lists that someone has edited are only added to."""
    revision = policy.get("revision")
    models = [model, *fallbacks]
    reply = await call(
        url,
        "configure_models",
        **({"add_models": models} if revision else {"allowed_models": models}),
        default_model=model,
        fallback_models=fallbacks,
        expected_revision=revision,
    )
    if not reply.get("ok"):
        message = f"the default model could not be set: {reply.get('error')}"
        raise SetupError(message)


async def _check_model(url: str, model: str) -> None:
    """Refuse a model, or an effort of it, that is not on offer."""
    base, _, variant = model.partition("#")
    listed = await call(url, "find_models", query=base)
    found = {str(entry["model"]): entry for entry in listed.get("models", [])}
    if base not in found:
        near = ", ".join(list(found)[:3] or listed.get("did_you_mean") or [])
        message = f"no connected provider offers {base}" + (
            f"; did you mean {near}?" if near else ""
        )
        raise SetupError(message)
    variants: list[str] = found[base].get("variants") or []
    if variant and variant not in variants:
        message = f"{base} has no variant {variant}; it has: " + (
            ", ".join(variants) or "none"
        )
        raise SetupError(message)


async def _choose_model(url: str, options: Options, say: Callable[[str], None]) -> str:
    """Make sure the default model can be used here, and return it."""
    say("Asking OpenCode for its models; the first time takes a few seconds...")
    report = await call(url, "doctor")
    # Before 0.13, "ok" only said that the program could be run.
    if not report.get("ok") or report.get("api_ok") is False:
        reasons = "; ".join(report.get("problems") or []) or report.get("api_error")
        message = f"the service runs, but OpenCode does not: {reasons}"
        raise SetupError(message)
    policy: dict[str, Any] = report.get("model_policy") or {}
    default = str(report.get("model"))
    if options.model:
        await _check_model(url, options.model)
        # On a fresh service the fallbacks are only the presets.
        kept: list[str] = policy["fallback_models"] if policy.get("revision") else []
        await _set_default(
            url, policy, options.model, [item for item in kept if item != options.model]
        )
        say(f"Default model: {options.model}")
        return options.model
    if report.get("model_available") is not False:
        say(f"Default model: {default}")
        return default
    listed = await call(
        url,
        "list_models",
        provider=FREE_PROVIDER,
        include_available=True,
        detail=True,
    )
    choices = free_choices(listed.get("available", []))
    if policy.get("revision"):
        # Somebody chose this model, and its provider may be back in a minute.
        message = (
            f"the default model, {default}, cannot be used at the moment. If its "
            "provider is not connected, sign in with 'opencode auth login'. To use "
            "another: subcontractor setup --model provider/model"
            + (f" (free: {', '.join(choices[:3])})" if choices else "")
        )
        raise SetupError(message)
    if not choices:
        message = (
            "no model can be used yet. Sign in to a provider with 'opencode auth "
            "login', then run 'subcontractor setup --model provider/model'"
        )
        raise SetupError(message)
    chosen = choices[0]
    await _set_default(
        url,
        policy,
        chosen,
        [name for name in choices[1:] if name in NO_RETENTION_FREE_MODELS],
    )
    say(f"Default model: {chosen} (free, needs no account)")
    if chosen not in NO_RETENTION_FREE_MODELS:
        say("  Its provider may keep what you send or train on it.")
    say(f"  How free models treat your data: {FREE_MODEL_TERMS}")
    say("  To use another: subcontractor setup --model provider/model")
    return chosen


async def _try_a_run(url: str, model: str, say: Callable[[str], None]) -> None:
    """Start one small run, so that the first real one does not disappoint."""
    folder = tempfile.mkdtemp(prefix="subcontractor-")
    started = time.monotonic()
    reply = await call(
        url,
        "run_agent",
        task="Reply with the single word: ready",
        path=folder,
        agent="plan",
        # An answer from another model would say nothing about this one.
        model=model,
        fallback_models="none",
        wait_s=_TRIAL_WAIT_S,
        until="attention",
    )
    run_id = reply.get("run_id")
    status = reply.get("status")
    left = ""
    if status == "completed":
        say(f"Test run: answered in {time.monotonic() - started:.0f} s")
        deleted = await call(url, "delete_agent", run_id=run_id)
        if not deleted.get("ok"):
            say(f"  It could not be deleted and stays in the list: {run_id}")
    elif status in _ACTIVE:
        stopped = await call(url, "cancel_agent", run_id=run_id)
        if stopped.get("status") in _ACTIVE:
            left = f". It could not be stopped either: see run {run_id}"
    if not left:
        await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
    if status != "completed":
        reason = reply.get("error") or f"still {status} after {_TRIAL_WAIT_S} s"
        message = f"the test run with {model} did not finish: {reason}{left}"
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
        # The command finds an installed service by itself.
        found, _ = installed_ports() or (DEFAULT_PORT, 0)
        port = "" if options.port == found else f" --port {options.port}"
        say(f"Open the dashboard:  subcontractor dashboard{port}")


async def _is_current(url: str, options: Options) -> bool:
    """Whether the installed service already runs this version, as asked."""
    if installed_ports() != (options.port, options.dashboard_port):
        return False
    report = await call(url, "doctor")
    return report.get("server_version") == __version__


async def set_up(options: Options, say: Callable[[str], None]) -> None:
    """Install and start the service unless one runs, then check it."""
    url = service_url(options.port)
    running = await is_subcontractor(url)
    installed = installed_ports()
    if running and installed is None:
        say(f"Service: already running on port {options.port}, left as it is")
    elif running and not _service_is_active():
        message = (
            f"a Subcontractor that setup did not install answers on port "
            f"{options.port}. Stop it, or choose another port with --port"
        )
        raise SetupError(message)
    elif running and options.model and await _is_current(url, options):
        # Another model needs no restart, which active runs would forbid.
        say(f"Service: running on port {options.port}")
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
        if installed is not None:
            await _refuse_unsafe_restart(installed[0], options)
        await _install_service(options, say)
    model = await _choose_model(url, options, say)
    if options.trial:
        await _try_a_run(url, model, say)
    _say_how_to_connect(options, say)


def remove(say: Callable[[str], None]) -> None:
    """Stop the service and remove its unit; saved runs stay."""
    target = unit_path()
    if not target.is_file():
        message = f"no service was installed by setup ({target} does not exist)"
        raise SetupError(message)
    _refuse_foreign_unit()
    _change_service("disable", "--now", UNIT_NAME)
    target.unlink()
    _change_service("daemon-reload")
    say(f"Service: stopped and removed ({UNIT_NAME})")
    say("Saved runs and settings are still in ~/.local/state/opencode-subagents")
    say("")
    say("To remove the rest:")
    say("  Program       uv tool uninstall subcontractor")
    say("  Claude Code   claude mcp remove --scope user subcontractor")
    say("  Codex         codex mcp remove subcontractor")
