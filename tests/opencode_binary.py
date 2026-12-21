"""Where the live tests find OpenCode, without importing the server module."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def opencode_binary() -> str:
    """Return OPENCODE_SUBAGENTS_BIN, else ``opencode`` on PATH or its local install."""
    configured = os.environ.get("OPENCODE_SUBAGENTS_BIN", "").strip()
    if configured:
        return configured
    return shutil.which("opencode") or str(
        Path.home() / ".opencode" / "bin" / "opencode"
    )
