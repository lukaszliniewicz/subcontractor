# pyright: reportPrivateUsage=false
"""Installing the service, choosing a model and the command line around them."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from subcontractor import cli, installer, opencode_binary
from subcontractor.installer import NO_RETENTION_FREE_MODELS, Options, SetupError
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path

DEEPSEEK, HY4 = NO_RETENTION_FREE_MODELS
GO = "opencode-go/deepseek-v4.1-flash"
PROGRAM = """#!/bin/sh
case "$1" in
  --version) echo "{version}" ;;
  serve) echo "{usage}" ;;
esac
"""


def _program(path: Path, version: str, usage: str = "--hostname --port") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PROGRAM.format(version=version, usage=usage))
    path.chmod(0o755)
    return path


def _model(
    name: str, *, price: float = 0, released: str = "2026-12-01"
) -> dict[str, Any]:
    return {
        "model": name,
        "enabled": True,
        "allowed": True,
        "tools": True,
        "cost_per_mtok": {"input": price, "output": price},
        "released": released,
    }


def _free(_port: int) -> bool:
    return False


def _taken(_port: int) -> bool:
    return True


class Service:
    """A running service as setup sees it: a few tools and what was asked."""

    def __init__(self) -> None:
        """Start as a healthy service with free models and nothing to do."""
        self.running = True
        self.model_available: bool | None = True
        self.models = [_model(HY4), _model(DEEPSEEK), _model("opencode/new-free")]
        self.active: list[dict[str, str]] = []
        self.trial: dict[str, Any] = {"status": "completed", "run_id": "run_1"}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def is_up(self, _url: str) -> bool:
        """Answer the probe."""
        return self.running

    async def call(self, _url: str, tool: str, **arguments: Any) -> dict[str, Any]:  # noqa: ANN401
        """Answer one tool call."""
        self.calls.append((tool, arguments))
        match tool:
            case "doctor":
                available = self.model_available
                return {"ok": True, "model": GO, "model_available": available}
            case "list_models":
                return {"available": self.models}
            case "find_models":
                wanted = arguments["query"].partition("#")[0]
                found = [entry for entry in self.models if entry["model"] == wanted]
                return {"models": found, "did_you_mean": [DEEPSEEK]}
            case "list_runs":
                asked = arguments["status"]
                return {"runs": [run for run in self.active if run["status"] == asked]}
            case "run_agent":
                return self.trial
            case _:
                return {"ok": True}

    def policy(self) -> dict[str, Any] | None:
        """What setup asked configure_models for, if anything."""
        return next((a for tool, a in self.calls if tool == "configure_models"), None)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give the test a home of its own, with nothing on the PATH."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return tmp_path


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Service:
    """Replace the service that setup talks to."""
    fake = Service()
    monkeypatch.setattr(installer, "call", fake.call)
    monkeypatch.setattr(installer, "is_subcontractor", fake.is_up)
    monkeypatch.setattr(installer, "port_in_use", _free)
    return fake


@pytest.fixture
def systemctl(monkeypatch: pytest.MonkeyPatch, service: Service) -> list[str]:
    """Record what systemd is asked to do; starting the service brings it up."""
    asked: list[str] = []

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        asked.append(" ".join(arguments))
        service.running = service.running or arguments[0] == "restart"
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(installer, "_systemctl", run)
    monkeypatch.setattr(installer, "has_user_services", lambda: True)
    return asked


def _options(**changes: Any) -> Options:  # noqa: ANN401
    return replace(Options(port=8090, dashboard_port=8095), **changes)


# --- Finding OpenCode ---------------------------------------------------------


def test_a_missing_opencode_is_named_with_the_remedy(home: Path) -> None:
    """No raw 'No such file or directory'."""
    with pytest.raises(opencode_binary.OpenCodeProblemError, match=r"opencode\.ai"):
        opencode_binary.find_opencode()
    assert not list(home.iterdir())


def test_the_desktop_app_is_passed_over_for_the_command_line(home: Path) -> None:
    """Both are called opencode; only one can serve."""
    _program(home / "bin" / "opencode", "opencode-rune 2.6.6", "usage: <app>")
    with pytest.raises(opencode_binary.OpenCodeProblemError, match="desktop app"):
        opencode_binary.find_opencode()
    local = _program(home / ".opencode" / "bin" / "opencode", "opencode v2.6.6")
    assert opencode_binary.find_opencode() == (str(local), "2.6.6")


def test_an_old_opencode_is_refused(home: Path) -> None:
    """Version 1 has another API."""
    _program(home / "bin" / "opencode", "1.14.2")
    with pytest.raises(opencode_binary.OpenCodeProblemError, match="needs version 2"):
        opencode_binary.find_opencode()


def test_last_words_are_short_and_plain() -> None:
    """Colour codes and blank lines do not belong in an error."""
    assert opencode_binary.last_words(["\x1b[31mError:\x1b[0m  no\n", "", "x "]) == (
        "Error: no / x"
    )
    assert len(opencode_binary.last_words(["y" * 5000])) < 500


# --- Choosing a model ---------------------------------------------------------


def test_free_models_that_keep_nothing_come_first() -> None:
    """The rest follow by age, and paid or unsuitable ones not at all."""
    no_tools = {**_model("opencode/chat-free"), "tools": False}
    models = [
        _model("opencode/old-free", released="2026-01-01"),
        _model("opencode/new-free", released="2026-12-20"),
        _model("opencode/paid", price=1),
        _model("selfhosted/zero"),
        no_tools,
        _model(HY4),
        _model(DEEPSEEK),
    ]
    assert installer.free_choices(models) == [
        DEEPSEEK,
        HY4,
        "opencode/new-free",
        "opencode/old-free",
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_an_unusable_default_gives_way_to_a_free_model(service: Service) -> None:
    """A newcomer has no paid plan, so the preset would fail their first run."""
    service.model_available = False
    said: list[str] = []
    await installer.set_up(_options(), said.append)
    assert service.policy() == {
        "allowed_models": [DEEPSEEK, HY4],
        "default_model": DEEPSEEK,
        "fallback_models": [HY4],
    }
    text = "\n".join(said)
    assert installer.FREE_MODEL_TERMS in text
    assert "http://127.0.0.1:8090/mcp" in text
    assert ("delete_agent", {"run_id": "run_1"}) in service.calls


@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_a_free_model_with_other_terms_is_announced(service: Service) -> None:
    """It may be used when nothing else is there, never as a silent fallback."""
    service.model_available = False
    service.models = [_model("opencode/a-free"), _model("opencode/b-free")]
    said: list[str] = []
    await installer.set_up(_options(trial=False), said.append)
    policy = service.policy()
    assert policy is not None
    assert policy["fallback_models"] == []
    assert any("train on it" in line for line in said)
    assert not any(tool == "run_agent" for tool, _ in service.calls)


@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_a_working_default_is_left_alone(service: Service) -> None:
    """Setup may be run on a service that someone has configured."""
    for known in (True, None):
        service.model_available = known
        await installer.set_up(_options(), lambda _line: None)
    assert service.policy() is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_a_chosen_model_must_exist(service: Service) -> None:
    """A typo is caught before it becomes the default."""
    await installer.set_up(_options(model=f"{HY4}#high"), lambda _line: None)
    policy = service.policy()
    assert policy is not None
    assert policy["default_model"] == f"{HY4}#high"
    with pytest.raises(SetupError, match=f"did you mean {DEEPSEEK}"):
        await installer.set_up(_options(model="opencode/nope"), lambda _line: None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_a_failing_test_run_fails_the_setup(service: Service) -> None:
    """Its reason is passed on."""
    service.trial = {"status": "failed", "error": "Model unavailable"}
    with pytest.raises(SetupError, match="Model unavailable"):
        await installer.set_up(_options(), lambda _line: None)


# --- The service --------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_installs_and_removes_the_service(
    home: Path, service: Service, systemctl: list[str]
) -> None:
    """The unit starts this program with the OpenCode that was found."""
    binary = _program(home / "bin" / "opencode", "opencode v2.6.6")
    service.running = False
    await installer.set_up(_options(port=8190, dashboard_port=0), lambda _line: None)
    unit = home / ".config" / "systemd" / "user" / "subcontractor.service"
    text = unit.read_text()
    assert '"serve" "--port" "8190" "--dashboard-port" "0"' in text
    assert f'"OPENCODE_SUBAGENTS_BIN={binary}"' in text
    assert systemctl == [
        "daemon-reload",
        "enable subcontractor.service",
        "restart subcontractor.service",
    ]
    installer.remove(lambda _line: None)
    assert not unit.exists()
    assert "disable --now subcontractor.service" in systemctl
    with pytest.raises(SetupError, match="no service was installed"):
        installer.remove(lambda _line: None)


@pytest.mark.asyncio
async def test_setup_never_restarts_under_active_runs(
    home: Path, service: Service, systemctl: list[str]
) -> None:
    """Running it again is an update, and an update interrupts agents."""
    _program(home / "bin" / "opencode", "opencode v2.6.6")
    unit = installer.unit_path()
    unit.parent.mkdir(parents=True)
    unit.write_text("old")
    service.active = [{"status": "needs_input"}]
    with pytest.raises(SetupError, match="1 run"):
        await installer.set_up(_options(), lambda _line: None)
    assert (unit.read_text(), systemctl) == ("old", [])
    service.active = []
    await installer.set_up(_options(), lambda _line: None)
    assert "ExecStart" in unit.read_text()


@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_setup_leaves_other_programs_and_services_alone(
    service: Service,
    systemctl: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service it did not install is checked, a foreign one refused."""
    await installer.set_up(_options(), lambda _line: None)
    assert systemctl == []
    service.running = False
    monkeypatch.setattr(installer, "port_in_use", _taken)
    with pytest.raises(SetupError, match="--port"):
        await installer.set_up(_options(), lambda _line: None)
    monkeypatch.setattr(installer, "port_in_use", _free)
    monkeypatch.setattr(installer, "has_user_services", lambda: False)
    with pytest.raises(SetupError, match="subcontractor serve"):
        await installer.set_up(_options(), lambda _line: None)
    assert not installer.unit_path().exists()


def test_unit_values_are_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Systemd expands %, and $ in commands, so paths with them need care."""
    monkeypatch.setenv("PATH", '/a%b:/c "d"$x')
    text = installer.unit_text(["/opt/100%/$a/sub"], "/bin/opencode", _options())
    assert 'ExecStart="/opt/100%%/$$a/sub" "serve"' in text
    assert r'Environment="PATH=/a%%b:/c \"d\"$x"' in text


def test_a_copy_in_uvs_cache_is_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uvx runs from a folder that may vanish under the service."""
    monkeypatch.setattr(sys, "prefix", "/home/me/.cache/uv/archive-v0/abc")
    with pytest.raises(SetupError, match="uv tool install"):
        installer.own_command()


# --- The command line ---------------------------------------------------------


def test_a_second_server_says_where_the_first_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each stdio client starts its own server, and only one can have the runs."""
    path = tmp_path / "state" / "runs.sqlite3"
    store = RunStore(path)
    assert store.load_all() == []
    monkeypatch.setenv("OPENCODE_SUBAGENTS_STATE_PATH", str(path))
    done = subprocess.run(
        [sys.executable, "-m", "subcontractor", "serve", "--transport", "stdio"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 1
    assert "http://127.0.0.1:8090/mcp" in done.stderr
    assert "Traceback" not in done.stderr


def test_commands_report_problems_without_a_traceback(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every expected failure is one line and an exit code."""

    async def nothing(_url: str) -> bool:
        return False

    monkeypatch.setattr(cli, "is_subcontractor", nothing)
    for command in ("doctor", "dashboard"):
        assert cli.main([command]) == 1
        assert "subcontractor setup" in capsys.readouterr().err


def test_dashboard_prints_the_link_when_asked(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """For machines without a browser, and for copying it elsewhere."""

    async def there(_url: str) -> bool:
        return True

    async def reply(_url: str, tool: str) -> dict[str, Any]:
        return {"ok": True, "login_url": f"http://x/{tool}"}

    opened: list[str] = []

    def no_browser(link: str) -> bool:
        opened.append(link)
        return False

    monkeypatch.setattr(cli, "is_subcontractor", there)
    monkeypatch.setattr(cli, "call", reply)
    monkeypatch.setattr(cli.webbrowser, "open", no_browser)
    assert cli.main(["dashboard", "--link"]) == 0
    assert opened == []
    assert capsys.readouterr().out == "http://x/open_dashboard\n"
    # No browser to be found: the link is the next best thing.
    assert cli.main(["dashboard"]) == 0
    assert "http://x/open_dashboard" in capsys.readouterr().out
