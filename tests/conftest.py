"""Keep the suite independent of the caller's service environment."""

from __future__ import annotations

import os

import pytest

_SERVICE_ENV_PREFIX = "OPENCODE_SUBAGENTS_"


@pytest.fixture(autouse=True)
def _hermetic_service_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Hide exported service settings from every test.

    ``server`` reads most settings once, at import, so a value exported by the
    developer's shell (an allowlist, a model, the production state database)
    would otherwise leak into whichever test imports it first. Tests that need
    a setting still set it explicitly with ``monkeypatch.setenv``. The default
    state path points at a disposable database, never the real one.
    """
    for name in list(os.environ):
        if name.startswith(_SERVICE_ENV_PREFIX):
            monkeypatch.delenv(name)
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH",
        str(tmp_path_factory.getbasetemp() / "default-state" / "runs.sqlite3"),
    )
