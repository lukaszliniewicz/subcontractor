"""Find the OpenCode command line, and say plainly what is wrong with it."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

INSTALL_HINT = (
    "Install OpenCode 2 (https://opencode.ai/docs), or set "
    "OPENCODE_SUBAGENTS_BIN to where its command is"
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_VERSION_RE = re.compile(r"\bv?(\d+)\.\d+\.\d+\S*")
_PROBE_TIMEOUT_S = 15
_MAX_OUTPUT_CHARS = 400
MIN_MAJOR_VERSION = 2


class OpenCodeProblemError(RuntimeError):
    """OpenCode is missing, too old or not the command-line version."""


def _local_install() -> Path:
    return Path.home() / ".opencode" / "bin" / "opencode"


def resolve_opencode_binary() -> str:
    """Resolve the OpenCode executable with an explicit and local-install fallback."""
    configured = os.environ.get("OPENCODE_SUBAGENTS_BIN", "").strip()
    if configured:
        expanded = Path(configured).expanduser()
        if expanded.is_absolute() or os.sep in configured:
            return str(expanded.resolve())
        return shutil.which(configured) or configured

    found = shutil.which("opencode")
    if found:
        return found
    local_install = _local_install()
    return str(local_install) if local_install.is_file() else "opencode"


def _output(*command: str) -> str:
    """What a command prints; raises when it cannot be run."""
    try:
        done = subprocess.run(  # noqa: S603 - the operator's own OpenCode
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        message = f"{command[0]} did not answer within {_PROBE_TIMEOUT_S} s"
        raise OpenCodeProblemError(message) from exc
    except OSError as exc:
        message = f"{command[0]} cannot be run: {exc.strerror or exc}"
        raise OpenCodeProblemError(message) from exc
    return done.stdout.decode("utf-8", "replace")


def _can_serve(binary: str) -> bool:
    """Whether this is the command line: the desktop app has the same name."""
    usage = _output(binary, "serve", "--help")
    return "--hostname" in usage and "--port" in usage


def _usable_version(binary: str) -> str:
    """The version of an OpenCode that this service can use; raises otherwise."""
    version = _VERSION_RE.search(_output(binary, "--version"))
    if version is not None and int(version[1]) < MIN_MAJOR_VERSION:
        message = (
            f"{binary} is OpenCode {version[0]}, and Subcontractor needs "
            f"version {MIN_MAJOR_VERSION}. Run 'opencode upgrade'."
        )
        raise OpenCodeProblemError(message)
    if version is None or not _can_serve(binary):
        message = (
            f"{binary} is not OpenCode's command line (the desktop app has the "
            f"same name). {INSTALL_HINT}."
        )
        raise OpenCodeProblemError(message)
    return version[0].removeprefix("v")


def find_opencode() -> tuple[str, str]:
    """Return the path and version of an OpenCode that this service can use."""
    candidates = [resolve_opencode_binary()]
    if not os.environ.get("OPENCODE_SUBAGENTS_BIN", "").strip():
        candidates.append(str(_local_install()))
    problem = OpenCodeProblemError(f"OpenCode was not found. {INSTALL_HINT}.")
    for binary in dict.fromkeys(candidates):
        if not shutil.which(binary):
            continue
        try:
            return binary, _usable_version(binary)
        except OpenCodeProblemError as exc:
            problem = exc
    raise problem


def last_words(lines: list[str]) -> str:
    """The end of a program's output, short and on one line, for an error."""
    cleaned = (" ".join(_ANSI_RE.sub("", line).split()) for line in lines)
    text = " / ".join(line for line in cleaned if line)
    return text if len(text) <= _MAX_OUTPUT_CHARS else f"…{text[-_MAX_OUTPUT_CHARS:]}"
