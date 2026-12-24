"""Local operator dashboard for the subagents MCP service.

The dashboard runs in the controller's own event loop but on a separate
loopback port, never on the MCP port that tunnels and clients target, and is
addressed as ``subagents.localhost`` so that its cookie is not shared with
every other local web server on ``127.0.0.1``.

Access is deliberately short-lived. Each service start writes a single-use
login link beside the run-state database; opening it trades the link for a
random session cookie held only in memory, and writes a fresh link. Restarting
the service signs every browser out. Every request must name
``subagents.localhost`` and this port, which defeats DNS rebinding, API reads
refuse cross-site fetches, and any non-GET request needs a matching
``Origin``.

Run controls (message, permission reply, question answer, cancel, model
switch) go through the same ``RunOperations`` as the MCP tools, so profile-use
fencing is identical.
They accept only ``application/json`` bodies, which a cross-site form cannot
send without a CORS preflight that this server never grants.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from subcontractor.operations import (
    DEFAULT_DISMISS_MESSAGE,
    DELIVERIES,
    MAX_DISMISS_MESSAGE_CHARS,
    PERMISSION_RESPONSES,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Generator

    from starlette.requests import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from subcontractor.controller import OpenCodeController
    from subcontractor.operations import RunOperations

    type _Action = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_LOG = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "dashboard_static"
DASHBOARD_HOST = "subagents.localhost"
LOGIN_URL_FILENAME = "dashboard.url"
COOKIE_NAME = "subagents_dashboard"
SESSION_MAX_AGE_S = 30 * 86_400
MAX_SESSIONS = 32
REFRESH_INTERVAL_S = 10.0
COALESCE_S = 0.25
STARTUP_TIMEOUT_S = 5.0
MAX_OUTPUT_PAGE_CHARS = 50_000
MAX_CONCURRENT_REQUESTS = 64
MAX_CONTROL_BODY_BYTES = 512 * 1024
MAX_MESSAGE_CHARS = 100_000
MAX_IDENTIFIER_CHARS = 200
_RUN_ID = re.compile(r"run_[0-9a-f]{1,64}")
_SESSION_ID = re.compile(r"ses_[0-9A-Za-z]{1,64}")
_HTTP_PERMANENT_REDIRECT = 308
_HTTP_BAD_REQUEST = 400
_HTTP_UNAUTHORISED = 401
_HTTP_FORBIDDEN = 403
_HTTP_NOT_FOUND = 404
_HTTP_CONFLICT = 409
_HTTP_TOO_LARGE = 413
_HTTP_UNSUPPORTED_MEDIA = 415
_HTTP_MISDIRECTED = 421
_HTTP_BAD_GATEWAY = 502
_WEBSOCKET_POLICY_VIOLATION = 1008
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self'; connect-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "cache-control": "no-store",
}


def write_private(path: Path, text: str) -> None:
    """Atomically replace a file that only this user may read."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(f"{text}\n")
        temporary.replace(path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
        raise


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(slots=True)
class LoginKeeper:
    """Single-use login links, and the browser sessions they open.

    A new link is written on every start; each works once and is replaced when
    spent. Sessions outlive a restart, or every upgrade would sign the operator
    out: the file holds only digests of their IDs, which sign nobody in.
    """

    login_url_path: Path
    base_url: str
    sessions_path: Path | None = None
    _nonce: str = ""
    _sessions: dict[str, float] = field(default_factory=dict[str, float])

    def load_sessions(self) -> None:
        """Take over the sessions of the previous service run."""
        if self.sessions_path is None:
            return
        try:
            saved: object = json.loads(self.sessions_path.read_text("ascii"))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(saved, dict):
            return
        now = time.time()
        for digest, expiry in cast("dict[str, object]", saved).items():
            if isinstance(expiry, int | float) and now < expiry <= (
                now + SESSION_MAX_AGE_S
            ):
                self._sessions[digest] = float(expiry)

    def _save_sessions(self) -> None:
        if self.sessions_path is None:
            return
        try:
            write_private(self.sessions_path, json.dumps(self._sessions))
        except OSError:
            _LOG.exception(
                "Could not save the dashboard session; it ends when the service stops"
            )
            # An older file could bring back a browser that has lost its place.
            with contextlib.suppress(OSError):
                self.sessions_path.unlink()

    def issue_link(self) -> str:
        """Write a fresh single-use login link and return it."""
        nonce = secrets.token_urlsafe(32)
        link = f"{self.base_url}login?nonce={nonce}"
        write_private(self.login_url_path, link)
        self._nonce = nonce
        return link

    def redeem(self, presented: str) -> str | None:
        """Spend the current link on a new session ID, or return None."""
        nonce = self._nonce
        if not nonce or not hmac.compare_digest(presented.encode(), nonce.encode()):
            return None
        self._nonce = ""
        now = time.time()
        self._sessions = {
            key: expiry for key, expiry in self._sessions.items() if expiry > now
        }
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=self._sessions.__getitem__)
            del self._sessions[oldest]
        session = secrets.token_urlsafe(32)
        self._sessions[_digest(session)] = now + SESSION_MAX_AGE_S
        self._save_sessions()
        try:
            self.issue_link()
        except OSError:
            _LOG.exception(
                "Could not write a new dashboard login link; the next sign-in "
                "needs a service restart"
            )
        return session

    def valid(self, presented: str) -> bool:
        """Whether a cookie value names a live session."""
        if not presented:
            return False
        expiry = self._sessions.get(_digest(presented))
        return expiry is not None and expiry > time.time()

    def close(self) -> None:
        """Remove the login link from disk: it points at a port now free."""
        self._nonce = ""
        with contextlib.suppress(FileNotFoundError):
            self.login_url_path.unlink()


class AsciiJSONResponse(JSONResponse):
    """JSON with non-ASCII escaped, so agent text cannot break UTF-8 encoding."""

    def render(self, content: Any) -> bytes:  # noqa: ANN401 - JSON boundary
        """Encode like ``json.dumps`` defaults, which tolerate lone surrogates."""
        return json.dumps(
            content, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        ).encode("ascii")


def session_cookie_name(port: int) -> str:
    """Name the session cookie after the port.

    Browsers share cookies across every port of a host, so two dashboards on
    one machine (production and staging) would otherwise sign each other out.
    """
    return f"{COOKIE_NAME}_{port}"


class LoopbackGuard:
    """Gate every request on host, fetch site and origin, then add headers.

    Only ``subagents.localhost:PORT`` is served. The loopback addresses that
    also reach this listener are redirected there, so a session cookie is never
    set for ``127.0.0.1`` or ``localhost``, whose cookies every other local web
    server would receive.
    """

    def __init__(self, app: ASGIApp, *, port: int) -> None:
        """Wrap ``app`` for a dashboard listening on ``port``."""
        self.app = app
        self.host = f"{DASHBOARD_HOST}:{port}"
        self.origin = f"http://{self.host}"
        self.aliases = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Reject foreign requests before routing; decorate every response."""
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": _WEBSOCKET_POLICY_VIOLATION})
            return
        if scope["type"] != "http":
            return

        async def decorated(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        rejection = self._rejection(scope)
        if rejection is not None:
            await rejection(scope, receive, decorated)
            return
        await self.app(scope, receive, decorated)

    def _rejection(self, scope: Scope) -> Response | None:
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        method = str(scope.get("method", "GET"))
        if host in self.aliases:
            if method in _SAFE_METHODS:
                return RedirectResponse(
                    self._canonical_url(scope), status_code=_HTTP_PERMANENT_REDIRECT
                )
            message = f"Use {self.origin}/ instead."
            return PlainTextResponse(message, status_code=_HTTP_FORBIDDEN)
        if host != self.host:
            return PlainTextResponse("Unknown host.", status_code=_HTTP_MISDIRECTED)
        path = str(scope.get("path", ""))
        if path.startswith("/api/") and headers.get("sec-fetch-site") == "cross-site":
            return PlainTextResponse("Cross-site request.", status_code=_HTTP_FORBIDDEN)
        if method not in _SAFE_METHODS and headers.get("origin") != self.origin:
            return PlainTextResponse("Origin not allowed.", status_code=_HTTP_FORBIDDEN)
        return None

    def _canonical_url(self, scope: Scope) -> str:
        """The same path and query on the dashboard's own host."""
        raw_path = cast("bytes | None", scope.get("raw_path"))
        path = raw_path.decode("latin-1") if raw_path else str(scope.get("path", "/"))
        query = cast("bytes", scope.get("query_string", b"")).decode("latin-1")
        return f"{self.origin}{path}?{query}" if query else f"{self.origin}{path}"


def _locked_page(login_url_path: Path, *, status_code: int) -> HTMLResponse:
    """Explain how to sign in without revealing any run data."""
    location = html.escape(str(login_url_path))
    spent = (
        "<p><strong>That link has already been used or has expired.</strong></p>"
        if status_code == _HTTP_FORBIDDEN
        else ""
    )
    body = f"""<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Sign in to Subcontractor</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/static/app.css">
</head>
<body class="locked">
<main class="locked-panel">
<h1>Sign in to Subcontractor</h1>
{spent}<p>This page opens with a link that works once. Get one in either way:</p>
<ul>
<li>Run this in a terminal: <code>subcontractor dashboard</code></li>
<li>Ask the agent you work with to open the Subcontractor dashboard.</li>
</ul>
<p>This browser then stays signed in for 30 days.</p>
<p class="hint">The current link is also in <code>{location}</code></p>
</main>
</body>
</html>
"""
    return HTMLResponse(body, status_code=status_code)


def _unauthorised() -> AsciiJSONResponse:
    return AsciiJSONResponse({"error": "unauthorised"}, status_code=_HTTP_UNAUTHORISED)


def _unknown_run() -> AsciiJSONResponse:
    return AsciiJSONResponse({"error": "unknown run"}, status_code=_HTTP_NOT_FOUND)


def _bounded_int(raw: str | None, *, default: int, low: int, high: int) -> int:
    try:
        value = int(raw) if raw is not None else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def _run_id(request: Request) -> str | None:
    """Accept only identifiers this service mints, never decoded paths."""
    run_id = str(request.path_params["run_id"])
    return run_id if _RUN_ID.fullmatch(run_id) else None


class _RejectedError(Exception):
    """A control request refused before it reaches the run operations."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


async def _json_object(request: Request) -> dict[str, Any]:
    """Read a bounded ``application/json`` body holding one JSON object."""
    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().lower() != "application/json":
        message = "send the request body as application/json"
        raise _RejectedError(_HTTP_UNSUPPORTED_MEDIA, message)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_CONTROL_BODY_BYTES:
        raise _RejectedError(_HTTP_TOO_LARGE, "request body is too large")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_CONTROL_BODY_BYTES:
            raise _RejectedError(_HTTP_TOO_LARGE, "request body is too large")
    try:
        body: object = json.loads(raw)
    except (ValueError, RecursionError):
        raise _RejectedError(_HTTP_BAD_REQUEST, "request body is not JSON") from None
    if not isinstance(body, dict):
        message = "request body must be a JSON object"
        raise _RejectedError(_HTTP_BAD_REQUEST, message)
    return cast("dict[str, Any]", body)


def _text_field(body: dict[str, Any], name: str, *, limit: int) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip():
        message = f"{name} must be a non-empty string"
        raise _RejectedError(_HTTP_BAD_REQUEST, message)
    if len(value) > limit:
        message = f"{name} is longer than {limit} characters"
        raise _RejectedError(_HTTP_TOO_LARGE, message)
    return value


def _choice_field(body: dict[str, Any], name: str, choices: frozenset[str]) -> str:
    value = body.get(name)
    if not isinstance(value, str) or value not in choices:
        message = f"{name} must be one of: {', '.join(sorted(choices))}"
        raise _RejectedError(_HTTP_BAD_REQUEST, message)
    return value


@dataclass(frozen=True, slots=True)
class DashboardRoutes:
    """Request handlers bound to one set of run operations, keeper and deployment."""

    operations: RunOperations
    keeper: LoginKeeper
    meta: dict[str, Any]
    cookie_name: str

    @property
    def controller(self) -> OpenCodeController:
        """The controller that the run operations act on."""
        return self.operations.controller

    def authorised(self, request: Request) -> bool:
        """Whether the request carries a live session cookie."""
        return self.keeper.valid(request.cookies.get(self.cookie_name, ""))

    async def index(self, request: Request) -> Response:
        """Serve the app shell, or the locked page without a valid session."""
        if not self.authorised(request):
            return _locked_page(
                self.keeper.login_url_path, status_code=_HTTP_UNAUTHORISED
            )
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    async def login(self, request: Request) -> Response:
        """Spend a single-use login link on an HttpOnly session cookie."""
        session = self.keeper.redeem(request.query_params.get("nonce", ""))
        if session is None:
            return _locked_page(self.keeper.login_url_path, status_code=_HTTP_FORBIDDEN)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            self.cookie_name,
            session,
            max_age=SESSION_MAX_AGE_S,
            path="/",
            httponly=True,
            samesite="lax",
        )
        return response

    async def state(self, request: Request) -> Response:
        """Return one full snapshot, as the event stream would send it."""
        if not self.authorised(request):
            return _unauthorised()
        return AsciiJSONResponse({**self.controller.observe(), "dashboard": self.meta})

    async def models(self, request: Request) -> Response:
        """List the models that runs may use, for choosing one."""
        if not self.authorised(request):
            return _unauthorised()
        try:
            offered = await self.controller.offered_models()
        except Exception as exc:  # noqa: BLE001 - OpenCode unreachable or refused
            _LOG.info("Model list unavailable: %s", type(exc).__name__)
            return AsciiJSONResponse(
                {"ok": False, "error": f"OpenCode did not answer: {exc}"},
                status_code=_HTTP_BAD_GATEWAY,
            )
        return AsciiJSONResponse({"ok": True, "models": offered})

    async def run_detail(self, request: Request) -> Response:
        """Return a run's permissions, an activity window and its output tail."""
        if not self.authorised(request):
            return _unauthorised()
        run_id = _run_id(request)
        if run_id is None:
            return _unknown_run()
        raw_cursor = request.query_params.get("cursor")
        cursor = (
            None
            if raw_cursor is None
            else _bounded_int(raw_cursor, default=0, low=0, high=2**62)
        )
        try:
            detail = self.controller.inspect_run(run_id, cursor=cursor)
        except ValueError:
            return _unknown_run()
        return AsciiJSONResponse(detail)

    async def run_output(self, request: Request) -> Response:
        """Return one bounded page of a run's retained output."""
        if not self.authorised(request):
            return _unauthorised()
        run_id = _run_id(request)
        if run_id is None:
            return _unknown_run()
        params = request.query_params
        offset = _bounded_int(params.get("offset"), default=0, low=0, high=2**62)
        limit = _bounded_int(
            params.get("limit"),
            default=MAX_OUTPUT_PAGE_CHARS,
            low=1,
            high=MAX_OUTPUT_PAGE_CHARS,
        )
        try:
            page = self.controller.get_output(run_id, offset=offset, limit=limit)
        except ValueError:
            return _unknown_run()
        return AsciiJSONResponse(page)

    async def child_output(self, request: Request) -> Response:
        """Return a child session's newest report and recent tool calls."""
        if not self.authorised(request):
            return _unauthorised()
        run_id = _run_id(request)
        session_id = str(request.path_params["session_id"])
        if run_id is None or not _SESSION_ID.fullmatch(session_id):
            return _unknown_run()
        try:
            detail = await self.controller.child_output(run_id, session_id)
        except ValueError:
            return _unknown_run()
        except Exception as exc:  # noqa: BLE001 - OpenCode unreachable or refused
            _LOG.info("Child output for %s unavailable: %s", run_id, type(exc).__name__)
            return AsciiJSONResponse(
                {
                    "ok": False,
                    "error": f"OpenCode did not answer ({type(exc).__name__}).",
                },
                status_code=_HTTP_BAD_GATEWAY,
            )
        return AsciiJSONResponse(detail)

    async def events(self, request: Request) -> Response:
        """Stream snapshots as server-sent events until the service closes."""
        if not self.authorised(request):
            return _unauthorised()
        return StreamingResponse(
            self.state_events(request.cookies.get(self.cookie_name, "")),
            media_type="text/event-stream",
            headers={"x-accel-buffering": "no"},
        )

    async def state_events(self, session: str) -> AsyncIterator[str]:
        """Yield full snapshots on change and on a fixed refresh interval.

        Ends with ``session``; the page then finds that it is signed out.
        """
        yield "retry: 3000\n\n"
        while self.keeper.valid(session):
            observation = self.controller.observe()
            generation = observation["service"]["state_generation"]
            payload = json.dumps(
                {**observation, "dashboard": self.meta}, separators=(",", ":")
            )
            yield f"id: {generation}\nevent: state\ndata: {payload}\n\n"
            if observation["service"]["closing"]:
                return
            latest = await self.controller.wait_for_state_change(
                generation, REFRESH_INTERVAL_S
            )
            if latest != generation:
                # Transitions tend to arrive in bursts; send one coalesced frame.
                await asyncio.sleep(COALESCE_S)

    async def send_message(self, request: Request) -> Response:
        """Steer, queue or interrupt with a new instruction."""

        async def act(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
            text = _text_field(body, "message", limit=MAX_MESSAGE_CHARS)
            delivery = _choice_field(body, "delivery", DELIVERIES)
            return await self.operations.message(run_id, text, delivery)

        return await self._perform(request, "message", act)

    async def respond(self, request: Request) -> Response:
        """Answer one pending permission request."""

        async def act(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
            request_id = _text_field(body, "request_id", limit=MAX_IDENTIFIER_CHARS)
            response = _choice_field(body, "response", PERMISSION_RESPONSES)
            return await self.operations.respond(run_id, request_id, response)

        return await self._perform(request, "permission reply", act)

    async def answer(self, request: Request) -> Response:
        """Answer or dismiss one pending question form."""

        async def act(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
            input_id = _text_field(body, "input_id", limit=MAX_IDENTIFIER_CHARS)
            dismiss = body.get("dismiss", False)
            if not isinstance(dismiss, bool):
                raise _RejectedError(_HTTP_BAD_REQUEST, "dismiss must be true or false")
            raw_answers: object = body.get("answers")
            if raw_answers is not None and not isinstance(raw_answers, dict):
                message = "answers must be an object keyed by field"
                raise _RejectedError(_HTTP_BAD_REQUEST, message)
            answers = cast("dict[str, Any] | None", raw_answers)
            note = body.get("message")
            if note is not None and not isinstance(note, str):
                raise _RejectedError(_HTTP_BAD_REQUEST, "message must be a string")
            if note is not None and len(note) > MAX_DISMISS_MESSAGE_CHARS:
                message = (
                    f"message is longer than {MAX_DISMISS_MESSAGE_CHARS} characters"
                )
                raise _RejectedError(_HTTP_TOO_LARGE, message)
            return await self.operations.answer(
                run_id, input_id, answers, dismiss=dismiss, message=note
            )

        return await self._perform(request, "input answer", act)

    async def cancel(self, request: Request) -> Response:
        """Cancel a run and its known child sessions."""

        async def act(run_id: str, _body: dict[str, Any]) -> dict[str, Any]:
            return await self.operations.cancel(run_id)

        return await self._perform(request, "cancel", act)

    async def switch_model(self, request: Request) -> Response:
        """Switch the model used for a run's subsequent turns."""

        async def act(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
            model = _text_field(body, "model", limit=MAX_IDENTIFIER_CHARS)
            return await self.operations.switch_model(run_id, model)

        return await self._perform(request, "model switch", act)

    async def set_subagents(self, request: Request) -> Response:
        """Change whether a run may start subagents."""

        async def act(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
            value: object = body.get("subagents")
            if not isinstance(value, str | list):
                message = "subagents must be a mode or a list of subagent names"
                raise _RejectedError(_HTTP_BAD_REQUEST, message)
            return await self.operations.set_subagents(
                run_id, cast("str | list[object]", value)
            )

        return await self._perform(request, "subagent setting", act)

    async def delete(self, request: Request) -> Response:
        """Delete a stopped run, its OpenCode sessions and its record."""

        async def act(run_id: str, _body: dict[str, Any]) -> dict[str, Any]:
            return await self.operations.delete(run_id)

        return await self._perform(request, "delete", act)

    async def set_run_limit(self, request: Request) -> Response:
        """Change how many runs may be active at once."""
        return await self._change_service(
            request, "max_concurrent_runs", self.operations.set_run_limit
        )

    async def set_default_model(self, request: Request) -> Response:
        """Change the model of new runs that name none."""
        return await self._change_service(
            request, "default_model", self.operations.set_default_model
        )

    async def _change_service(
        self,
        request: Request,
        name: str,
        change: Callable[[object], Awaitable[dict[str, Any]]],
    ) -> Response:
        """Authorise, validate and apply one service setting."""
        if not self.authorised(request):
            return _unauthorised()
        try:
            body = await _json_object(request)
        except _RejectedError as exc:
            return AsciiJSONResponse(
                {"ok": False, "error": exc.message}, status_code=exc.status_code
            )
        result = await change(body.get(name))
        if result.get("ok"):
            _LOG.info("Dashboard set %s to %s", name, result[name])
            return AsciiJSONResponse(result)
        return AsciiJSONResponse(result, status_code=_HTTP_BAD_REQUEST)

    async def _perform(self, request: Request, action: str, act: _Action) -> Response:
        """Authorise, validate and apply one control, then report its outcome.

        A refusal from the operations (``ok: false``) is a 409 carrying the
        operation's own error text, so the operator sees why it did not happen.
        """
        if not self.authorised(request):
            return _unauthorised()
        run_id = _run_id(request)
        if run_id is None or not self.controller.has_run(run_id):
            return _unknown_run()
        try:
            result = await act(run_id, await _json_object(request))
        except _RejectedError as exc:
            return AsciiJSONResponse(
                {"ok": False, "error": exc.message}, status_code=exc.status_code
            )
        if result.get("ok"):
            _LOG.info("Dashboard %s on %s applied", action, run_id)
            return AsciiJSONResponse(result)
        reason = result.get("error") or result.get("status")
        _LOG.info("Dashboard %s on %s refused: %r", action, run_id, reason)
        return AsciiJSONResponse(result, status_code=_HTTP_CONFLICT)


def build_dashboard_app(
    operations: RunOperations,
    *,
    keeper: LoginKeeper,
    port: int,
    meta: dict[str, Any],
) -> ASGIApp:
    """Create the guarded ASGI application for one dashboard listener."""
    routes = DashboardRoutes(operations, keeper, meta, session_cookie_name(port))
    app = Starlette(
        routes=[
            Route("/", routes.index, methods=["GET"]),
            Route("/login", routes.login, methods=["GET"]),
            Route("/api/state", routes.state, methods=["GET"]),
            Route("/api/events", routes.events, methods=["GET"]),
            Route("/api/runs/{run_id}", routes.run_detail, methods=["GET"]),
            Route("/api/runs/{run_id}/output", routes.run_output, methods=["GET"]),
            Route("/api/runs/{run_id}/message", routes.send_message, methods=["POST"]),
            Route("/api/runs/{run_id}/respond", routes.respond, methods=["POST"]),
            Route("/api/runs/{run_id}/answer", routes.answer, methods=["POST"]),
            Route("/api/runs/{run_id}/cancel", routes.cancel, methods=["POST"]),
            Route("/api/runs/{run_id}/model", routes.switch_model, methods=["POST"]),
            Route(
                "/api/runs/{run_id}/subagents", routes.set_subagents, methods=["POST"]
            ),
            Route("/api/runs/{run_id}/delete", routes.delete, methods=["POST"]),
            Route("/api/models", routes.models, methods=["GET"]),
            Route("/api/service/limit", routes.set_run_limit, methods=["POST"]),
            Route("/api/service/model", routes.set_default_model, methods=["POST"]),
            Route(
                "/api/runs/{run_id}/children/{session_id}",
                routes.child_output,
                methods=["GET"],
            ),
            Mount("/static", app=StaticFiles(directory=STATIC_DIR), name="static"),
        ]
    )
    return LoopbackGuard(app, port=port)


class _EmbeddedServer(uvicorn.Server):
    """A uvicorn server that leaves process signals to the MCP server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        """Install nothing: the host process owns SIGINT and SIGTERM."""
        yield


@dataclass(slots=True)
class RunningDashboard:
    """Handle for a dashboard listener started inside the current loop."""

    url: str
    port: int
    login_url_path: Path
    keeper: LoginKeeper
    _server: uvicorn.Server
    _task: asyncio.Task[None]

    async def stop(self) -> None:
        """Withdraw the login link, then let uvicorn drain within its timeout."""
        self.keeper.close()
        self._server.should_exit = True
        await self._task


def _listen(family: socket.AddressFamily, host: str, port: int) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def _bind_loopback(port: int, *, attempts: int = 5) -> list[socket.socket]:
    """Bind 127.0.0.1 and, where IPv6 exists, ::1 on the same port.

    ``subagents.localhost`` may resolve to either address. Leaving ::1 free
    would let another local user listen there and receive the session cookie,
    so a busy ::1 port is as fatal as a busy 127.0.0.1 port.
    """
    for _ in range(attempts if port == 0 else 1):
        ipv4 = _listen(socket.AF_INET, "127.0.0.1", port)
        bound = int(ipv4.getsockname()[1])
        try:
            ipv6 = _listen(socket.AF_INET6, "::1", bound)
        except OSError as exc:
            if exc.errno in {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT}:
                return [ipv4]  # No IPv6 loopback, so nobody can take it either.
            ipv4.close()
            if exc.errno == errno.EADDRINUSE and port == 0:
                continue  # An ephemeral pick collided; try another port.
            raise
        return [ipv4, ipv6]
    raise OSError(errno.EADDRINUSE, "no free loopback port on both addresses")


async def _serve(server: uvicorn.Server, sockets: list[socket.socket]) -> None:
    try:
        await server.serve(sockets=sockets)
    except SystemExit as exc:  # uvicorn exits the process on startup failure
        message = "dashboard server failed to start"
        raise RuntimeError(message) from exc
    finally:
        for sock in sockets:
            sock.close()


async def start_dashboard(  # noqa: PLR0913 - what one deployment is made of
    operations: RunOperations,
    *,
    port: int,
    state_dir: Path,
    version: str,
    mcp_url: str | None = None,
    sessions_path: Path | None = None,
) -> RunningDashboard:
    """Bind loopback ``port`` (0 picks a free port) and serve the dashboard.

    The socket is bound here rather than by uvicorn so that a busy port is an
    ordinary ``OSError`` for the caller instead of uvicorn's process exit. A
    previous run's login link is removed first: it can only point at a port
    that someone else may now hold. Sign-ins outlast the service only with a
    ``sessions_path``.
    """
    login_url_path = state_dir / LOGIN_URL_FILENAME
    with contextlib.suppress(FileNotFoundError):
        login_url_path.unlink()
    sockets = _bind_loopback(port)
    bound_port = int(sockets[0].getsockname()[1])
    url = f"http://{DASHBOARD_HOST}:{bound_port}/"
    keeper = LoginKeeper(login_url_path, url, sessions_path)
    keeper.load_sessions()
    meta: dict[str, Any] = {
        "version": version,
        "deployment": state_dir.name,
        "mcp_url": mcp_url,
        "home": str(Path.home()),
        "started_at": time.time(),
        "dismiss_message": DEFAULT_DISMISS_MESSAGE,
    }
    app = build_dashboard_app(operations, keeper=keeper, port=bound_port, meta=meta)
    config = uvicorn.Config(
        app,
        lifespan="off",
        log_config=None,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        limit_concurrency=MAX_CONCURRENT_REQUESTS,
        timeout_graceful_shutdown=2,
    )
    server = _EmbeddedServer(config)
    task = asyncio.create_task(_serve(server, sockets), name="subagents-dashboard")
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while not server.started and not task.done():
        if time.monotonic() > deadline:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await task
            message = "dashboard server did not start in time"
            raise RuntimeError(message)
        await asyncio.sleep(0.02)
    if task.done():
        await task  # Re-raise the startup failure.
        message = "dashboard server stopped during startup"
        raise RuntimeError(message)
    keeper.issue_link()
    return RunningDashboard(url, bound_port, login_url_path, keeper, server, task)
