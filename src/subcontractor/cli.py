"""The ``subcontractor`` command."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import webbrowser
from typing import TYPE_CHECKING

from subcontractor import __version__, installer, wait_for_run
from subcontractor.opencode_binary import OpenCodeProblemError
from subcontractor.service_client import (
    DEFAULT_DASHBOARD_PORT,
    DEFAULT_PORT,
    call,
    is_subcontractor,
    service_url,
)
from subcontractor.state_store import StateInUseError

if TYPE_CHECKING:
    from collections.abc import Sequence

_DASHBOARD_PORT_SETTING = "OPENCODE_SUBAGENTS_DASHBOARD_PORT"


def _say(line: str) -> None:
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def _fail(message: object) -> int:
    sys.stderr.write(f"subcontractor: {message}\n")
    return 1


def _serve(args: argparse.Namespace) -> int:
    """Run the server in this process."""
    if args.dashboard_port is not None:
        os.environ[_DASHBOARD_PORT_SETTING] = str(args.dashboard_port)
    elif args.transport != "stdio":
        # A client that starts its own server over stdio gets no dashboard
        # unless asked: several such servers would compete for one port.
        os.environ.setdefault(_DASHBOARD_PORT_SETTING, str(DEFAULT_DASHBOARD_PORT))
    try:
        # Settings are read, and the database is opened, on import.
        from subcontractor import server  # noqa: PLC0415
    except StateInUseError as exc:
        return _fail(exc)
    server.serve(args.transport, args.host, args.port)
    return 0


def _setup(args: argparse.Namespace) -> int:
    options = installer.Options(
        port=args.port,
        dashboard_port=args.dashboard_port,
        model=args.model,
        trial=not args.no_test_run,
    )
    asyncio.run(installer.set_up(options, _say))
    return 0


def _uninstall(_args: argparse.Namespace) -> int:
    installer.remove(_say)
    return 0


async def _doctor_report(port: int) -> int:
    url = service_url(port)
    if not await is_subcontractor(url):
        return _fail(f"no service answers at {url}. Start it with: subcontractor setup")
    report = await call(url, "doctor")
    problems: list[str] = report.get("problems") or []
    if not problems and report.get("api_ok") is False:
        # Services before 0.13 do not list problems.
        problems = [report.get("api_error") or "OpenCode does not answer"]
    _say(f"Subcontractor {report.get('server_version')} at {url}")
    _say(f"OpenCode: {report.get('opencode_version') or 'not found'}")
    _say(f"Default model: {report.get('model')}")
    for problem in problems:
        _say(f"Problem: {problem}")
    if not problems:
        _say("No problems found")
    return 1 if problems else 0


def _doctor(args: argparse.Namespace) -> int:
    return asyncio.run(_doctor_report(args.port))


async def _login_link(port: int) -> str:
    """Ask the service for a link that signs one browser in."""
    url = service_url(port)
    if not await is_subcontractor(url):
        message = f"no service answers at {url}. Start it with: subcontractor setup"
        raise installer.SetupError(message)
    reply = await call(url, "open_dashboard")
    if not reply.get("ok"):
        raise installer.SetupError(str(reply.get("error")))
    return str(reply["login_url"])


def _dashboard(args: argparse.Namespace) -> int:
    link = asyncio.run(_login_link(args.port))
    if args.link or not webbrowser.open(link):
        _say(link)
        if not args.link:
            _say("Open this link in a browser on this machine. It works once.")
    return 0


def _wait(args: argparse.Namespace) -> int:
    return wait_for_run.run(args)


def _add_port(parser: argparse.ArgumentParser, preset: int) -> None:
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", str(preset))),
        help="port of the service (default %(default)s)",
    )


def _parser() -> argparse.ArgumentParser:
    # Without a port, the commands mean the service that setup installed, and
    # running setup again leaves it where it is.
    installed, installed_dashboard = installer.installed_ports() or (
        DEFAULT_PORT,
        DEFAULT_DASHBOARD_PORT,
    )
    parser = argparse.ArgumentParser(
        prog="subcontractor",
        description="Hand work to coding agents over MCP, and supervise them.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(metavar="command", required=True)

    setup = commands.add_parser(
        "setup",
        help="install the background service, choose a model and check both",
        description="Install or update the background service, make sure the default "
        "model can be used, start a short test run and show how to connect a client. "
        "It is safe to run again.",
    )
    _add_port(setup, installed)
    setup.add_argument(
        "--dashboard-port",
        type=int,
        default=installed_dashboard,
        help="port of the dashboard (default %(default)s; 0 for none)",
    )
    setup.add_argument("--model", help="default model for new runs, as provider/model")
    setup.add_argument(
        "--no-test-run", action="store_true", help="do not send a test prompt"
    )
    setup.set_defaults(run=_setup)

    dashboard = commands.add_parser("dashboard", help="open the dashboard, signed in")
    _add_port(dashboard, installed)
    dashboard.add_argument(
        "--link", action="store_true", help="print the link instead of opening it"
    )
    dashboard.set_defaults(run=_dashboard)

    doctor = commands.add_parser("doctor", help="say what is wrong, if anything")
    _add_port(doctor, installed)
    doctor.set_defaults(run=_doctor)

    wait = commands.add_parser(
        "wait", help="wait for a run, for use as a background job"
    )
    wait_for_run.add_arguments(wait)
    if "OPENCODE_SUBAGENTS_URL" not in os.environ:
        wait.set_defaults(url=service_url(installed))
    wait.set_defaults(run=_wait)

    serve = commands.add_parser("serve", help="run the server in this terminal")
    serve.add_argument(
        "--transport",
        default=os.environ.get("MCP_TRANSPORT", "streamable-http"),
        choices=["streamable-http", "stdio", "sse"],
        help="how clients connect (default streamable-http)",
    )
    serve.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"))
    _add_port(serve, DEFAULT_PORT)
    serve.add_argument(
        "--dashboard-port",
        type=int,
        help=f"port of the dashboard (default {DEFAULT_DASHBOARD_PORT}, or none "
        "with stdio; 0 for none)",
    )
    serve.set_defaults(run=_serve)

    uninstall = commands.add_parser(
        "uninstall", help="remove the background service; saved runs stay"
    )
    uninstall.set_defaults(run=_uninstall)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    args = _parser().parse_args(argv)
    try:
        return int(args.run(args))
    except (installer.SetupError, OpenCodeProblemError) as exc:
        return _fail(exc)
    except KeyboardInterrupt:
        return 130
