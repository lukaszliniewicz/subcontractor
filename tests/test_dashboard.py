# pyright: reportPrivateUsage=false
# Deliberate white-box seams: the controller's run table, closing flag and
# notifier, the dashboard's binding helper and the server's start-up helpers.
"""Tests for the loopback operator dashboard and its server wiring."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import stat
import time
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from subcontractor import dashboard
from subcontractor.controller import OpenCodeController, RunState
from subcontractor.dashboard import (
    MAX_CONTROL_BODY_BYTES,
    MAX_IDENTIFIER_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_OUTPUT_PAGE_CHARS,
    DashboardRoutes,
    LoginKeeper,
    build_dashboard_app,
    session_cookie_name,
    start_dashboard,
)
from subcontractor.operations import DEFAULT_DISMISS_MESSAGE, RunOperations
from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Coroutine
    from pathlib import Path

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

_PORT = 8099
_ORIGIN = f"http://{dashboard.DASHBOARD_HOST}:{_PORT}"
_BASE_URL = f"{_ORIGIN}/"
_CANONICAL_HOST = f"{dashboard.DASHBOARD_HOST}:{_PORT}"
_COOKIE = session_cookie_name(_PORT)
_ALIAS_HOSTS = (f"127.0.0.1:{_PORT}", f"localhost:{_PORT}")
_META: dict[str, Any] = {
    "version": "test",
    "deployment": "unit",
    "home": "/home/operator",
    "started_at": 1_700_000_000.0,
}
_RUN_SENTINEL = "run_5e17e1"
_OUTPUT_SENTINEL = "OUTPUT_SENTINEL_TEXT"
_CONTROL_RUN = "run_0a1b2c"

# One entry per control route: URL suffix, request body, recorded operation
# name and the exact arguments that operation must receive.
_CONTROLS: list[tuple[str, dict[str, object], str, tuple[object, ...]]] = [
    (
        "message",
        {"message": "please continue", "delivery": "steer"},
        "message",
        (_CONTROL_RUN, "please continue", "steer"),
    ),
    (
        "respond",
        {"request_id": "perm_1", "response": "always"},
        "respond",
        (_CONTROL_RUN, "perm_1", "always"),
    ),
    (
        "answer",
        {"input_id": "frm_1", "answers": {"q0": "Postgres", "q1": ["a", "b"]}},
        "answer",
        (_CONTROL_RUN, "frm_1", {"q0": "Postgres", "q1": ["a", "b"]}, False, None),
    ),
    ("cancel", {}, "cancel", (_CONTROL_RUN,)),
    (
        "model",
        {"model": "provider/other"},
        "switch_model",
        (_CONTROL_RUN, "provider/other"),
    ),
    (
        "subagents",
        {"subagents": ["explore"]},
        "set_subagents",
        (_CONTROL_RUN, ["explore"]),
    ),
    ("delete", {}, "delete", (_CONTROL_RUN,)),
]
_CONTROL_IDS = [entry[0] for entry in _CONTROLS]


def _controller_with_run(
    tmp_path: Path, *, run_id: str = _CONTROL_RUN
) -> OpenCodeController:
    """Return a store-less controller holding one observable run."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        run_id,
        f"ses_{run_id}",
        tmp_path,
        "plan",
        result=_OUTPUT_SENTINEL,
    )
    controller._runs[run.run_id] = run
    return controller


def _operations(controller: OpenCodeController, tmp_path: Path) -> RunOperations:
    """Bind the real run controls to a throw-away profile store."""
    return RunOperations(controller, ProfileStore(tmp_path / "agents"))


class _FakeController:
    """Just enough controller for the routes: a table of known run ids."""

    def __init__(self, run_ids: set[str]) -> None:
        """Hold the run ids that the fake operations will accept."""
        self.run_ids = run_ids

    def has_run(self, run_id: str) -> bool:
        """Report whether the fake controller holds ``run_id``."""
        return run_id in self.run_ids


class _FakeOperations:
    """Record every control call and answer with one scripted result."""

    def __init__(
        self, *, run_id: str = _CONTROL_RUN, result: dict[str, Any] | None = None
    ) -> None:
        """Accept one run id and, optionally, a canned operation result."""
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.result = {"ok": True, "status": "done"} if result is None else result
        self.controller = _FakeController({run_id})

    async def message(self, run_id: str, message: str, delivery: str) -> dict[str, Any]:
        """Record a message control."""
        self.calls.append(("message", (run_id, message, delivery)))
        return self.result

    async def respond(
        self, run_id: str, request_id: str, response: str
    ) -> dict[str, Any]:
        """Record a permission reply control."""
        self.calls.append(("respond", (run_id, request_id, response)))
        return self.result

    async def answer(
        self,
        run_id: str,
        input_id: str,
        answers: object = None,
        *,
        dismiss: bool = False,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Record a question answer or dismissal."""
        self.calls.append(("answer", (run_id, input_id, answers, dismiss, message)))
        return self.result

    async def cancel(self, run_id: str) -> dict[str, Any]:
        """Record a cancel control."""
        self.calls.append(("cancel", (run_id,)))
        return self.result

    async def switch_model(self, run_id: str, model: str) -> dict[str, Any]:
        """Record a model switch control."""
        self.calls.append(("switch_model", (run_id, model)))
        return self.result

    async def set_subagents(self, run_id: str, subagents: object) -> dict[str, Any]:
        """Record a subagent setting change."""
        self.calls.append(("set_subagents", (run_id, subagents)))
        return self.result

    async def delete(self, run_id: str) -> dict[str, Any]:
        """Record a deletion."""
        self.calls.append(("delete", (run_id,)))
        return self.result


def _fake_operations(
    *, run_id: str = _CONTROL_RUN, result: dict[str, Any] | None = None
) -> tuple[_FakeOperations, RunOperations]:
    """Return the recording fake and the operations-typed view of it."""
    fake = _FakeOperations(run_id=run_id, result=result)
    return fake, cast("RunOperations", fake)


def _keeper(tmp_path: Path) -> LoginKeeper:
    """Return a login keeper rooted in the test directory."""
    return LoginKeeper(tmp_path / dashboard.LOGIN_URL_FILENAME, _BASE_URL)


def _app(
    operations: RunOperations, *, keeper: LoginKeeper, port: int = _PORT
) -> ASGIApp:
    """Build the guarded dashboard app for an in-process HTTP client."""
    return build_dashboard_app(operations, keeper=keeper, port=port, meta=_META)


def _client(app: ASGIApp, *, port: int = _PORT) -> httpx.AsyncClient:
    """Return an in-process HTTP client that names the dashboard host."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=f"http://{dashboard.DASHBOARD_HOST}:{port}",
    )


def _json(response: httpx.Response) -> dict[str, Any]:
    """Return a JSON object response body."""
    return cast("dict[str, Any]", response.json())


def _read(path: Path) -> str:
    """Read a small file written by the dashboard."""
    return path.read_text(encoding="ascii")


def _write(path: Path, text: str) -> None:
    """Write a small file expected by the dashboard."""
    path.write_text(text, encoding="ascii")


def _exists(path: Path) -> bool:
    """Return whether a small test path exists."""
    return path.exists()


def _listing(directory: Path) -> list[str]:
    """Return sorted entry names for a small test directory."""
    return sorted(entry.name for entry in directory.iterdir())


def _nonce(link: str) -> str:
    """Return the nonce carried by an issued login link."""
    return link.split("nonce=", 1)[1]


def _sign_in(keeper: LoginKeeper) -> str:
    """Issue and redeem a link, returning the live session ID."""
    session = keeper.redeem(_nonce(keeper.issue_link()))
    assert session is not None
    return session


async def _login(client: httpx.AsyncClient, keeper: LoginKeeper) -> None:
    """Sign in through the real login route so the client holds a session."""
    response = await client.get("/login", params={"nonce": _nonce(keeper.issue_link())})
    assert response.status_code == 303


def _assert_security_headers(response: httpx.Response) -> None:
    """Every dashboard response carries the hardening headers."""
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"


def _event_data(body: str) -> dict[str, Any]:
    """Decode the JSON payload of the first state frame in an SSE body."""
    payload = next(line for line in body.splitlines() if line.startswith("data: "))
    return cast("dict[str, Any]", json.loads(payload.removeprefix("data: ")))


def _frame_id(frame: str) -> int:
    """Return the numeric id of one SSE state frame."""
    line = next(line for line in frame.splitlines() if line.startswith("id: "))
    return int(line.removeprefix("id: "))


def _free_on_ipv4(port: int) -> bool:
    """Whether 127.0.0.1 may be bound on ``port`` right now."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def test_the_session_cookie_is_named_after_the_port() -> None:
    """Two dashboards on one host must not overwrite each other's session."""
    assert session_cookie_name(8099) == "subagents_dashboard_8099"
    assert session_cookie_name(8099) != session_cookie_name(8100)


def test_issue_link_writes_a_private_single_use_link(tmp_path: Path) -> None:
    """The link is a 0600 file whose only content is the returned URL."""
    keeper = _keeper(tmp_path)
    link = keeper.issue_link()
    path = keeper.login_url_path
    assert link.startswith(f"{_BASE_URL}login?nonce=")
    assert _nonce(link)
    assert _read(path) == f"{link}\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _listing(tmp_path) == [dashboard.LOGIN_URL_FILENAME]


def test_redeem_spends_one_nonce_and_rotates_the_link(tmp_path: Path) -> None:
    """A link works exactly once and is replaced by a fresh working link."""
    keeper = _keeper(tmp_path)
    link = keeper.issue_link()
    original = _read(keeper.login_url_path)
    assert keeper.redeem("") is None
    assert keeper.redeem("not-the-nonce") is None
    assert _read(keeper.login_url_path) == original

    nonce = _nonce(link)
    session = keeper.redeem(nonce)
    assert session is not None
    assert session != nonce
    assert keeper.valid(session)
    assert keeper.redeem(nonce) is None

    rotated = _read(keeper.login_url_path).strip()
    assert rotated.startswith(f"{_BASE_URL}login?nonce=")
    assert rotated != link
    successor = keeper.redeem(_nonce(rotated))
    assert successor is not None
    assert successor != session
    assert keeper.valid(successor)


@pytest.mark.asyncio
async def test_valid_accepts_only_live_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only unexpired session IDs validate; nonces and junk never do."""
    keeper = _keeper(tmp_path)
    session = _sign_in(keeper)
    assert keeper.valid(session)
    assert keeper.valid("") is False
    assert keeper.valid("unknown-session") is False

    spent_nonce = _nonce(keeper.issue_link())
    assert keeper.redeem(spent_nonce) is not None
    assert keeper.valid(spent_nonce) is False

    monkeypatch.setattr(dashboard, "SESSION_MAX_AGE_S", 0.3)
    expiring = _sign_in(keeper)
    assert keeper.valid(expiring)
    await asyncio.sleep(0.4)
    assert keeper.valid(expiring) is False
    assert keeper.valid(session)


def test_max_sessions_evicts_the_oldest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keeping at most three sessions signs the first browser out."""
    monkeypatch.setattr(dashboard, "MAX_SESSIONS", 3)
    keeper = _keeper(tmp_path)
    sessions = [_sign_in(keeper) for _ in range(4)]
    assert keeper.valid(sessions[0]) is False
    assert [keeper.valid(session) for session in sessions[1:]] == [True, True, True]


def test_sessions_outlive_the_service_but_links_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade must not sign the operator out; a link names a port now free."""
    saved = tmp_path / "sessions.json"

    def started() -> LoginKeeper:
        keeper = _keeper(tmp_path)
        keeper.sessions_path = saved
        keeper.load_sessions()
        return keeper

    keeper = started()
    session = _sign_in(keeper)
    outstanding = _nonce(keeper.issue_link())
    keeper.close()
    assert _exists(keeper.login_url_path) is False
    assert keeper.redeem(outstanding) is None
    # Private, and of no use to someone who reads it.
    assert saved.stat().st_mode & 0o077 == 0
    assert session not in saved.read_text()

    assert started().valid(session)
    monkeypatch.setattr(dashboard, "SESSION_MAX_AGE_S", 60)
    assert started().valid(session) is False, "no session may last longer than allowed"


def test_no_older_session_file_is_left_when_saving_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It could bring back a browser that has been signed out since."""
    keeper = _keeper(tmp_path)
    keeper.sessions_path = tmp_path / "sessions.json"
    first = _sign_in(keeper)
    write = dashboard.write_private

    def full(path: Path, text: str) -> None:
        if path == keeper.sessions_path:
            raise OSError
        write(path, text)

    monkeypatch.setattr(dashboard, "write_private", full)
    second = _sign_in(keeper)
    assert (keeper.valid(first), keeper.valid(second)) == (True, True)
    assert _exists(keeper.sessions_path) is False


@pytest.mark.parametrize(
    "damage",
    ["", "[]", "{", '{"a": "soon"}', '{"a": true}', "[" * 200_000],
    ids=["empty", "list", "cut", "text", "true", "nested"],
)
def test_damaged_session_files_are_ignored(tmp_path: Path, damage: str) -> None:
    """Signing in again is the worst that can happen."""
    keeper = _keeper(tmp_path)
    keeper.sessions_path = tmp_path / "sessions.json"
    keeper.sessions_path.write_text(damage)
    keeper.load_sessions()
    assert keeper.valid("a") is False
    assert keeper.valid(_sign_in(keeper))


def test_redeem_returns_a_session_when_rotation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed link rotation still signs in and is reported as an error."""
    keeper = _keeper(tmp_path)
    nonce = _nonce(keeper.issue_link())

    def failing(*_args: object, **_kwargs: object) -> None:
        msg = "disk is full"
        raise OSError(msg)

    monkeypatch.setattr(dashboard, "write_private", failing)
    with caplog.at_level(logging.ERROR):
        session = keeper.redeem(nonce)
    assert session is not None
    assert keeper.valid(session)
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


@pytest.mark.asyncio
async def test_guard_serves_only_the_canonical_host(tmp_path: Path) -> None:
    """Aliases redirect safe reads to the canonical host; anything else 421s."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        for host in (
            "evil.example",
            "127.0.0.1:1",
            f"[::1]:{_PORT}",
            f"{dashboard.DASHBOARD_HOST}:1",
        ):
            for path in ("/", "/login", "/static/index.html"):
                response = await client.get(path, headers={"host": host})
                assert response.status_code == 421
        for host in _ALIAS_HOSTS:
            for method, path in (
                ("GET", "/"),
                ("GET", "/login"),
                ("GET", "/static/index.html"),
                ("HEAD", "/api/state"),
            ):
                response = await client.request(method, path, headers={"host": host})
                assert response.status_code == 308
                assert response.headers["location"] == f"{_ORIGIN}{path}"
            refused = await client.post(
                "/api/state", json={}, headers={"host": host, "origin": _ORIGIN}
            )
            assert refused.status_code == 403
        home = await client.get("/", headers={"host": _CANONICAL_HOST})
        login = await client.get("/login", headers={"host": _CANONICAL_HOST})
        static = await client.get(
            "/static/index.html", headers={"host": _CANONICAL_HOST}
        )
    assert (home.status_code, login.status_code, static.status_code) == (401, 403, 200)


@pytest.mark.asyncio
async def test_the_alias_login_redirect_does_not_spend_the_nonce(
    tmp_path: Path,
) -> None:
    """A login link used on an alias host survives the redirect to the canonical one."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    nonce = _nonce(keeper.issue_link())
    async with _client(app) as client:
        redirected = await client.get(
            "/login",
            params={"nonce": nonce},
            headers={"host": f"127.0.0.1:{_PORT}"},
        )
        assert redirected.status_code == 308
        assert redirected.headers["location"] == f"{_ORIGIN}/login?nonce={nonce}"
        accepted = await client.get("/login", params={"nonce": nonce})
    assert accepted.status_code == 303
    assert accepted.headers["set-cookie"].startswith(f"{_COOKIE}=")


@pytest.mark.asyncio
async def test_the_alias_redirect_preserves_encoding_and_query(tmp_path: Path) -> None:
    """Percent-encoded paths and query strings are replayed byte for byte."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        response = await client.get(
            "/sta%74ic/a%20b.css?x=%2F&y=1&y=2",
            headers={"host": f"localhost:{_PORT}"},
        )
    assert response.status_code == 308
    assert response.headers["location"] == f"{_ORIGIN}/sta%74ic/a%20b.css?x=%2F&y=1&y=2"


@pytest.mark.asyncio
async def test_guard_accepts_the_dashboard_host(tmp_path: Path) -> None:
    """subagents.localhost is an allowed host and a matching write origin."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        state = await client.get("/api/state", headers={"host": _CANONICAL_HOST})
        routed = await client.post("/api/state", headers={"origin": _ORIGIN})
    assert state.status_code == 200
    # The guard lets it through, so the router answers with its own refusal.
    assert routed.status_code == 405


@pytest.mark.asyncio
async def test_guard_rejects_cross_site_api_reads(tmp_path: Path) -> None:
    """A cross-site fetch of an API read is refused even with a live session."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        cross = await client.get("/api/state", headers={"sec-fetch-site": "cross-site"})
        same = await client.get("/api/state", headers={"sec-fetch-site": "same-origin"})
        typed = await client.get("/api/state", headers={"sec-fetch-site": "none"})
        absent = await client.get("/api/state")
    assert cross.status_code == 403
    assert same.status_code == 200
    assert typed.status_code == 200
    assert absent.status_code == 200


@pytest.mark.asyncio
async def test_guard_requires_the_canonical_origin_for_writes(tmp_path: Path) -> None:
    """Only the canonical origin may authorise a write, never an alias."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        for headers in (
            {},
            {"origin": "http://evil.example"},
            {"origin": f"http://127.0.0.1:{_PORT}"},
            {"origin": f"http://localhost:{_PORT}"},
        ):
            response = await client.post("/api/state", headers=headers)
            assert response.status_code == 403
        routed = await client.post("/api/state", headers={"origin": _ORIGIN})
    assert routed.status_code == 405


@pytest.mark.asyncio
async def test_guard_closes_websockets_and_ignores_other_scopes() -> None:
    """Non-HTTP scopes never reach the app; websockets close with 1008."""
    calls: list[str] = []
    messages: list[Message] = []

    async def app(scope: Scope, _receive: Receive, _send: Send) -> None:
        calls.append(str(scope["type"]))

    async def receive() -> Message:
        return {"type": "websocket.receive"}

    async def send(message: Message) -> None:
        messages.append(message)

    guard = dashboard.LoopbackGuard(app, port=_PORT)

    websocket_scope: Scope = {"type": "websocket"}
    await guard(websocket_scope, receive, send)
    assert messages == [{"type": "websocket.close", "code": 1008}]
    assert calls == []

    messages.clear()
    lifespan_scope: Scope = {"type": "lifespan"}
    await guard(lifespan_scope, receive, send)
    assert messages == []
    assert calls == []


@pytest.mark.asyncio
async def test_security_headers_cover_success_and_rejection(tmp_path: Path) -> None:
    """Hardening headers are added to 200, 401 and 421 responses alike."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with (
        _client(app) as authenticated,
        _client(app) as anonymous,
    ):
        await _login(authenticated, keeper)
        accepted = await authenticated.get("/api/state")
        locked = await anonymous.get("/api/state")
        misdirected = await anonymous.get(
            "/api/state", headers={"host": "evil.example"}
        )
    assert (accepted.status_code, locked.status_code, misdirected.status_code) == (
        200,
        401,
        421,
    )
    for response in (accepted, locked, misdirected):
        _assert_security_headers(response)


@pytest.mark.asyncio
async def test_unauthenticated_requests_are_locked_and_data_free(
    tmp_path: Path,
) -> None:
    """Without a session only the escaped login-link path is revealed."""
    controller = _controller_with_run(tmp_path, run_id=_RUN_SENTINEL)
    deploy = tmp_path / "a&b" / "deploy"
    deploy.mkdir(parents=True)
    keeper = LoginKeeper(deploy / dashboard.LOGIN_URL_FILENAME, _BASE_URL)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        page = await client.get("/")
        assert page.status_code == 401
        assert page.headers["content-type"].startswith("text/html")
        assert "a&amp;b" in page.text
        assert "a&b" not in page.text
        assert _RUN_SENTINEL not in page.text
        assert _OUTPUT_SENTINEL not in page.text
        for path in (
            "/api/state",
            "/api/events",
            f"/api/runs/{_RUN_SENTINEL}",
            f"/api/runs/{_RUN_SENTINEL}/output",
        ):
            response = await client.get(path)
            assert response.status_code == 401
            assert _json(response) == {"error": "unauthorised"}
        client.cookies.set(_COOKIE, "not-a-session")
        wrong_page = await client.get("/")
        wrong_api = await client.get("/api/state")
    assert wrong_page.status_code == 401
    assert "a&amp;b" in wrong_page.text
    assert wrong_api.status_code == 401
    assert _json(wrong_api) == {"error": "unauthorised"}


@pytest.mark.asyncio
async def test_login_exchanges_the_nonce_for_a_cookie(tmp_path: Path) -> None:
    """The login link sets a week-long HttpOnly cookie and works only once."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    nonce = _nonce(keeper.issue_link())
    async with _client(app) as client:
        missing = await client.get("/login")
        wrong = await client.get("/login", params={"nonce": "not-the-nonce"})
        accepted = await client.get("/login", params={"nonce": nonce})
        home = await client.get("/")
        reused = await client.get("/login", params={"nonce": nonce})
    assert missing.status_code == 403
    assert missing.headers["content-type"].startswith("text/html")
    assert wrong.status_code == 403
    assert accepted.status_code == 303
    assert accepted.headers["location"] == "/"
    cookies = accepted.headers.get_list("set-cookie")
    assert len(cookies) == 1
    header = cookies[0]
    value = header.split(";", 1)[0].split("=", 1)[1]
    assert value != nonce
    assert len(value) >= 32
    lowered = header.lower()
    assert lowered.startswith(f"{_COOKIE}={value}".lower())
    assert "httponly" in lowered
    assert "samesite=lax" in lowered
    assert "path=/" in lowered
    assert "max-age=2592000" in lowered
    assert home.status_code == 200
    assert home.headers["content-type"].startswith("text/html")
    assert reused.status_code == 403


@pytest.mark.asyncio
async def test_state_endpoint_returns_the_observation_with_meta(
    tmp_path: Path,
) -> None:
    """The snapshot is the controller observation plus deployment metadata."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.get("/api/state")
    assert response.status_code == 200
    payload = _json(response)
    expected = controller.observe()
    payload["service"].pop("observed_at")
    expected["service"].pop("observed_at")
    assert payload["service"] == expected["service"]
    assert payload["runs"] == expected["runs"]
    assert payload["dashboard"] == _META


@pytest.mark.asyncio
async def test_state_endpoint_carries_usage_and_a_pending_retry(
    tmp_path: Path,
) -> None:
    """Token totals per model and per run, and a waiting retry, reach the page."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_7e57", "ses_7e57", tmp_path, "build", model="azure/deepseek")
    run.retry_due_at = 1_800_000_000.0
    controller._runs[run.run_id] = run
    controller._observe_usage(
        run,
        "ses_7e57",
        {
            "model": {"providerID": "azure", "id": "deepseek"},
            "cost": 0.0,
            "tokens": {
                "input": 1200,
                "output": 30,
                "reasoning": 5,
                "cache": {"read": 9000, "write": 0},
            },
            "time": {"created": int(time.time() * 1000)},
        },
    )
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.get("/api/state")
    payload = _json(response)
    (observed,) = payload["runs"]
    assert observed["retry_due_at"] == 1_800_000_000.0
    assert observed["usage"]["fresh"] == 1235
    assert observed["usage"]["cache_read"] == 9000
    # No cost came with the tokens: reported as such, not as free.
    assert observed["usage"]["cost_status"] == "unreported"
    (model,) = payload["usage"]["models"]
    assert model["model"] == "azure/deepseek"
    assert model["day"]["input"] == 1200
    assert model["day"]["cost_status"] == "unreported"
    assert len(model["series_fresh"]) == 60
    assert sum(model["series_fresh"][-2:]) == 1235


@pytest.mark.asyncio
async def test_run_detail_passes_the_cursor_through(tmp_path: Path) -> None:
    """A run inspection forwards a numeric cursor and rejects unknown runs."""
    controller = OpenCodeController("opencode", "provider/model")
    activity: list[dict[str, Any]] = [
        {"seq": seq, "at": float(seq), "type": "tool", "data": {}}
        for seq in range(250, 350)
    ]
    controller._runs["run_0a1b2c"] = RunState(
        "run_0a1b2c",
        "ses_0a1b2c",
        tmp_path,
        "plan",
        activity=activity,
        activity_base=250,
    )
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        default = await client.get("/api/runs/run_0a1b2c")
        later = await client.get("/api/runs/run_0a1b2c", params={"cursor": 300})
        malformed = await client.get("/api/runs/run_0a1b2c", params={"cursor": "abc"})
        unknown = await client.get("/api/runs/run_dead")
    assert default.status_code == 200
    assert _json(default) == controller.inspect_run("run_0a1b2c")
    assert _json(later) == controller.inspect_run("run_0a1b2c", cursor=300)
    assert _json(malformed) == controller.inspect_run("run_0a1b2c", cursor=0)
    assert _json(later)["activity"] != _json(default)["activity"]
    assert _json(malformed)["activity_gap"] is True
    assert unknown.status_code == 404
    assert _json(unknown) == {"error": "unknown run"}


@pytest.mark.asyncio
async def test_lone_surrogates_are_escaped_not_fatal(tmp_path: Path) -> None:
    """Agent text with a lone surrogate still serialises with an ASCII body."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._runs["run_6f70"] = RunState(
        "run_6f70",
        "ses_6f70",
        tmp_path,
        "plan",
        error="ls \ud800",
        pending_permissions={"perm_1": {"command": "ls \ud800"}},
    )
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        detail = await client.get("/api/runs/run_6f70")
        state = await client.get("/api/state")
    assert detail.status_code == 200
    assert state.status_code == 200
    assert r"\ud800" in detail.text
    assert r"\ud800" in state.text
    assert "\ud800" not in detail.text


@pytest.mark.asyncio
async def test_malformed_run_ids_are_unknown(tmp_path: Path) -> None:
    """Only matchable run identifiers reach the controller at all."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        known = await client.get("/api/runs/run_0a1b2c")
        for path in (
            "/api/runs/RUN_0A",
            "/api/runs/run_zz",
            "/api/runs/run_0a/output",
            "/api/runs/run_zz/output",
        ):
            response = await client.get(path)
            assert response.status_code == 404
            assert _json(response) == {"error": "unknown run"}
    assert known.status_code == 200


@pytest.mark.asyncio
async def test_output_endpoint_bounds_the_page(tmp_path: Path) -> None:
    """The output page is capped, negative offsets are zero and unknown runs 404."""
    controller = OpenCodeController("opencode", "provider/model")
    result = "a" * 60_000
    controller._runs["run_0abc"] = RunState(
        "run_0abc", "ses_0abc", tmp_path, "plan", result=result
    )
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        capped = await client.get(
            "/api/runs/run_0abc/output", params={"limit": 999_999}
        )
        negative = await client.get("/api/runs/run_0abc/output", params={"offset": -5})
        unknown = await client.get("/api/runs/run_missing/output")
    assert capped.status_code == 200
    page = _json(capped)
    assert len(page["output_text"]) == MAX_OUTPUT_PAGE_CHARS
    assert page["output_text"] == result[:MAX_OUTPUT_PAGE_CHARS]
    assert negative.status_code == 200
    first = _json(negative)
    assert first["offset"] == 0
    assert first["earlier_output_expired"] is False
    assert first["output_text"] == result[:MAX_OUTPUT_PAGE_CHARS]
    assert unknown.status_code == 404
    assert _json(unknown) == {"error": "unknown run"}


def _control_headers(**extra: str) -> dict[str, str]:
    """Return POST headers that satisfy the loopback origin guard."""
    return {"origin": _ORIGIN, **extra}


def _json_headers(**extra: str) -> dict[str, str]:
    """Return control headers declaring an ``application/json`` body."""
    return _control_headers(**{"content-type": "application/json", **extra})


def _control_url(suffix: str, run_id: str = _CONTROL_RUN) -> str:
    """Return the URL of one control route for ``run_id``."""
    return f"/api/runs/{run_id}/{suffix}"


@pytest.mark.parametrize(
    ("suffix", "body", "call", "args"), _CONTROLS, ids=_CONTROL_IDS
)
@pytest.mark.asyncio
async def test_control_routes_apply_the_operation(
    tmp_path: Path,
    suffix: str,
    body: dict[str, object],
    call: str,
    args: tuple[object, ...],
) -> None:
    """A signed-in control with a valid body runs once and returns its result."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url(suffix), json=body, headers=_control_headers()
        )
    assert response.status_code == 200
    assert _json(response) == fake.result
    assert fake.calls == [(call, args)]


@pytest.mark.parametrize(
    ("suffix", "body", "call", "args"), _CONTROLS, ids=_CONTROL_IDS
)
@pytest.mark.asyncio
async def test_a_refused_control_is_a_conflict(
    tmp_path: Path,
    suffix: str,
    body: dict[str, object],
    call: str,
    args: tuple[object, ...],
) -> None:
    """An operation refusing the control becomes a 409 with its own error."""
    refused = {"ok": False, "error": "x"}
    fake, operations = _fake_operations(result=refused)
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url(suffix), json=body, headers=_control_headers()
        )
    assert response.status_code == 409
    assert _json(response) == refused
    assert fake.calls == [(call, args)]


@pytest.mark.parametrize("suffix", _CONTROL_IDS)
@pytest.mark.asyncio
async def test_controls_require_a_session(tmp_path: Path, suffix: str) -> None:
    """Without a session cookie every control is unauthorised and never runs."""
    fake, operations = _fake_operations()
    app = _app(operations, keeper=_keeper(tmp_path))
    async with _client(app) as client:
        response = await client.post(
            _control_url(suffix), json={}, headers=_control_headers()
        )
    assert response.status_code == 401
    assert _json(response) == {"error": "unauthorised"}
    assert fake.calls == []


@pytest.mark.parametrize("run_id", ["RUN_0A", "run_zz", "run_dead"])
@pytest.mark.asyncio
async def test_controls_reject_malformed_and_unknown_runs(
    tmp_path: Path, run_id: str
) -> None:
    """Only well-formed ids of held runs reach an operation."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("cancel", run_id), json={}, headers=_control_headers()
        )
    assert response.status_code == 404
    assert _json(response) == {"error": "unknown run"}
    assert fake.calls == []


@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
    ],
    ids=["missing", "plain", "form", "multipart"],
)
@pytest.mark.asyncio
async def test_controls_require_a_json_content_type(
    tmp_path: Path, content_type: str | None
) -> None:
    """Anything that a cross-site form could send is refused before parsing."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    headers = _control_headers()
    if content_type is not None:
        headers["content-type"] = content_type
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("message"),
            content=b'{"message": "hi", "delivery": "queue"}',
            headers=headers,
        )
    assert response.status_code == 415
    assert _json(response)["ok"] is False
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_charset_parameter_is_accepted(tmp_path: Path) -> None:
    """A JSON media type with a charset parameter still reaches the operation."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("message"),
            content=b'{"message": "hi", "delivery": "queue"}',
            headers=_control_headers(
                **{"content-type": "application/json; charset=utf-8"}
            ),
        )
    assert response.status_code == 200
    assert fake.calls == [("message", (_CONTROL_RUN, "hi", "queue"))]


@pytest.mark.parametrize(
    "body",
    [b"{not json", b"[]", b'"hi"', b"[" * 100_000, b"7", b"null", b"true"],
    ids=["invalid", "array", "string", "nested", "number", "null", "boolean"],
)
@pytest.mark.asyncio
async def test_controls_reject_unusable_bodies(tmp_path: Path, body: bytes) -> None:
    """Bodies must be a JSON object; pathological nesting is a 400, not a 500."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("cancel"), content=body, headers=_json_headers()
        )
    assert response.status_code == 400
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_declared_oversized_body_is_too_large(tmp_path: Path) -> None:
    """A Content-Length above the limit is refused without reading the body."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("cancel"),
            content=b"x" * (MAX_CONTROL_BODY_BYTES + 1),
            headers=_json_headers(),
        )
    assert response.status_code == 413
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_streamed_oversized_body_is_too_large(tmp_path: Path) -> None:
    """A chunked body without Content-Length is bounded while it streams."""

    async def oversized() -> AsyncGenerator[bytes, None]:
        yield b"{"
        yield b" " * MAX_CONTROL_BODY_BYTES

    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        request = client.build_request(
            "POST",
            _control_url("cancel"),
            content=oversized(),
            headers=_json_headers(),
        )
        assert "content-length" not in request.headers
        response = await client.send(request)
    assert response.status_code == 413
    assert fake.calls == []


@pytest.mark.parametrize(
    ("suffix", "body", "status"),
    [
        ("message", {"delivery": "steer"}, 400),
        ("message", {"message": "", "delivery": "steer"}, 400),
        ("message", {"message": "   ", "delivery": "steer"}, 400),
        ("message", {"message": 7, "delivery": "steer"}, 400),
        ("message", {"message": "ok"}, 400),
        ("message", {"message": "ok", "delivery": "shout"}, 400),
        ("message", {"message": "ok", "delivery": ["steer"]}, 400),
        ("respond", {"request_id": "perm_1", "response": "maybe"}, 400),
        ("answer", {"answers": {"q0": "x"}}, 400),
        ("answer", {"input_id": "frm_1", "answers": ["x"]}, 400),
        ("answer", {"input_id": "frm_1", "dismiss": "yes"}, 400),
        ("answer", {"input_id": "frm_1", "dismiss": True, "message": 3}, 400),
        (
            "answer",
            {"input_id": "frm_1", "dismiss": True, "message": "m" * 4001},
            413,
        ),
        ("model", {"model": 5}, 400),
        (
            "message",
            {"message": "x" * (MAX_MESSAGE_CHARS + 1), "delivery": "queue"},
            413,
        ),
        (
            "respond",
            {"request_id": "r" * (MAX_IDENTIFIER_CHARS + 1), "response": "once"},
            413,
        ),
        ("subagents", {}, 400),
        ("subagents", {"subagents": 3}, 400),
    ],
    ids=[
        "message-missing",
        "message-empty",
        "message-blank",
        "message-number",
        "delivery-missing",
        "delivery-invalid",
        "delivery-list",
        "response-invalid",
        "input-id-missing",
        "answers-list",
        "dismiss-string",
        "dismiss-message-number",
        "dismiss-message-too-long",
        "model-number",
        "message-too-long",
        "request-id-too-long",
        "subagents-missing",
        "subagents-number",
    ],
)
@pytest.mark.asyncio
async def test_controls_validate_their_fields(
    tmp_path: Path, suffix: str, body: dict[str, object], status: int
) -> None:
    """Malformed fields are refused before the operation is called."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url(suffix), json=body, headers=_control_headers()
        )
    assert response.status_code == status
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_message_at_the_character_limit_is_accepted(tmp_path: Path) -> None:
    """Exactly MAX_MESSAGE_CHARS is allowed; the bound is inclusive."""
    text = "x" * MAX_MESSAGE_CHARS
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("message"),
            json={"message": text, "delivery": "interrupt"},
            headers=_control_headers(),
        )
    assert response.status_code == 200
    assert fake.calls == [("message", (_CONTROL_RUN, text, "interrupt"))]


@pytest.mark.asyncio
async def test_a_surrogate_message_is_refused_before_any_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unencodable message never reaches the controller or a profile."""
    controller = OpenCodeController("opencode", "provider/model")
    store = ProfileStore(tmp_path / "profiles")

    async def unexpected(*_args: object, **_kwargs: object) -> dict[str, object]:
        pytest.fail("controller.message must not be called for invalid Unicode")

    monkeypatch.setattr(controller, "message", unexpected)
    operations = RunOperations(controller, store)
    result = await operations.message("run_1", "broken \ud800 text", "interrupt")
    assert result == {"ok": False, "error": "message contains invalid Unicode"}
    assert store.list_uses() == []


@pytest.mark.asyncio
async def test_the_route_refuses_a_surrogate_message(tmp_path: Path) -> None:
    """A JSON escape for a lone surrogate is a 409, never a broken dispatch."""
    controller = _controller_with_run(tmp_path)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("message"),
            content=b'{"message": "broken \\ud800 text", "delivery": "queue"}',
            headers=_json_headers(),
        )
    assert response.status_code == 409
    assert _json(response) == {
        "ok": False,
        "error": "message contains invalid Unicode",
    }
    run = controller._runs[_CONTROL_RUN]
    assert controller._client is None
    assert run.activity == []


@pytest.mark.asyncio
async def test_a_widest_permitted_message_fits_the_body_limit(tmp_path: Path) -> None:
    """MAX_MESSAGE_CHARS three-byte characters exceed 256 KiB but are accepted."""
    text = "漢" * MAX_MESSAGE_CHARS
    payload = json.dumps(
        {"message": text, "delivery": "queue"}, ensure_ascii=False
    ).encode()
    assert 256 * 1024 < len(payload) <= MAX_CONTROL_BODY_BYTES
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("message"), content=payload, headers=_json_headers()
        )
    assert response.status_code == 200
    assert fake.calls == [("message", (_CONTROL_RUN, text, "queue"))]


@pytest.mark.parametrize("suffix", _CONTROL_IDS)
@pytest.mark.asyncio
async def test_control_guard_rejects_bad_origins_and_methods(
    tmp_path: Path, suffix: str
) -> None:
    """Controls need an exact loopback Origin and are POST-only."""
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        missing = await client.post(_control_url(suffix), json={})
        foreign = await client.post(
            _control_url(suffix),
            json={},
            headers={"origin": "http://evil.example"},
        )
        read = await client.get(_control_url(suffix))
    assert missing.status_code == 403
    assert foreign.status_code == 403
    assert read.status_code == 405
    assert fake.calls == []


@pytest.mark.asyncio
async def test_applied_and_refused_controls_are_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One INFO line per control, never carrying the operator's message text."""
    message_text = "exfiltrate the thing"
    fake, operations = _fake_operations()
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    caplog.set_level(logging.INFO, logger="subcontractor.dashboard")
    async with _client(app) as client:
        await _login(client, keeper)
        applied = await client.post(
            _control_url("message"),
            json={"message": message_text, "delivery": "queue"},
            headers=_control_headers(),
        )
        fake.result = {"ok": False, "error": "nope"}
        refused = await client.post(
            _control_url("message"),
            json={"message": message_text, "delivery": "queue"},
            headers=_control_headers(),
        )
    assert (applied.status_code, refused.status_code) == (200, 409)
    records = [
        record for record in caplog.records if record.name == "subcontractor.dashboard"
    ]
    assert len(records) == 2
    applied_text, refused_text = (record.getMessage() for record in records)
    assert "message" in applied_text
    assert _CONTROL_RUN in applied_text
    assert "applied" in applied_text
    assert "'nope'" in refused_text
    assert _CONTROL_RUN in refused_text
    assert message_text not in applied_text
    assert message_text not in refused_text
    assert message_text not in caplog.text


@pytest.mark.asyncio
async def test_a_refusal_without_an_error_logs_the_status(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unconfirmed cancellation is logged by its status, not as ``None``."""
    refused = {"ok": False, "status": "cancel_unconfirmed"}
    _fake, operations = _fake_operations(result=refused)
    keeper = _keeper(tmp_path)
    app = _app(operations, keeper=keeper)
    caplog.set_level(logging.INFO, logger="subcontractor.dashboard")
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("cancel"), json={}, headers=_control_headers()
        )
    assert response.status_code == 409
    assert _json(response) == refused
    records = [
        record for record in caplog.records if record.name == "subcontractor.dashboard"
    ]
    assert len(records) == 1
    assert "'cancel_unconfirmed'" in records[0].getMessage()
    assert _CONTROL_RUN in records[0].getMessage()


@pytest.mark.asyncio
async def test_cancelling_a_completed_run_reports_its_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle terminal run without background work keeps its outcome."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._runs["run_c0c0"] = RunState(
        "run_c0c0", "ses_c0c0", tmp_path, "plan", phase="completed"
    )

    async def request(method: str, path: str, **_kwargs: object) -> httpx.Response:
        assert method == "GET"
        assert path in {"/api/session", "/api/experimental/job"}
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(controller, "_request", request)
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("cancel", "run_c0c0"), json={}, headers=_control_headers()
        )
    assert response.status_code == 200
    assert _json(response) == {
        "ok": True,
        "run_id": "run_c0c0",
        "status": "completed",
        "workspace_quiescence": "unverified",
    }
    assert controller._client is None
    run = controller._runs["run_c0c0"]
    assert run.phase == "completed"
    assert run.activity == []


@pytest.mark.asyncio
async def test_a_message_is_refused_while_permissions_are_pending(
    tmp_path: Path,
) -> None:
    """Pending permissions block a new prompt before any backend dispatch."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._runs["run_d0d0"] = RunState(
        "run_d0d0",
        "ses_d0d0",
        tmp_path,
        "plan",
        phase="running",
        pending_permissions={"perm_1": {"id": "perm_1", "action": "ask"}},
    )
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("message", "run_d0d0"),
            json={"message": "carry on", "delivery": "queue"},
            headers=_control_headers(),
        )
    assert response.status_code == 409
    body = _json(response)
    assert body["ok"] is False
    assert "pending permissions" in body["error"]
    assert controller._client is None
    assert controller._runs["run_d0d0"].phase == "running"
    assert controller._runs["run_d0d0"].activity == []


@pytest.mark.asyncio
async def test_a_model_switch_outside_the_policy_is_refused(tmp_path: Path) -> None:
    """The model policy refuses an unapproved model without touching OpenCode."""
    controller = OpenCodeController("opencode", "provider/model")
    controller._runs["run_e0e0"] = RunState("run_e0e0", "ses_e0e0", tmp_path, "plan")
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.post(
            _control_url("model", "run_e0e0"),
            json={"model": "provider/other"},
            headers=_control_headers(),
        )
    assert response.status_code == 409
    body = _json(response)
    assert body["ok"] is False
    assert "not allowed" in body["error"]
    assert controller._client is None
    assert controller._runs["run_e0e0"].model is None
    assert controller._runs["run_e0e0"].activity == []


def test_has_run_reports_only_held_runs(tmp_path: Path) -> None:
    """has_run answers from the in-memory run table without raising."""
    controller = _controller_with_run(tmp_path, run_id="run_f00d")
    assert controller.has_run("run_f00d")
    assert controller.has_run("run_0a1b2c") is False
    assert controller.has_run("RUN_F00D") is False


@pytest.mark.asyncio
async def test_event_stream_closes_with_one_final_snapshot(tmp_path: Path) -> None:
    """A closing service sends a single state frame and ends the stream."""
    controller = _controller_with_run(tmp_path)
    controller._closing = True
    keeper = _keeper(tmp_path)
    app = _app(_operations(controller, tmp_path), keeper=keeper)
    async with _client(app) as client:
        await _login(client, keeper)
        response = await client.get("/api/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    body = response.text
    assert body.startswith("retry: 3000")
    assert body.count("event: state") == 1
    assert f"id: {controller.state_generation}\n" in body
    data = _event_data(body)
    assert data["service"]["closing"] is True
    assert data["dashboard"] == _META


@pytest.mark.asyncio
async def test_state_events_end_with_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open stream must not outlast the sign-in that opened it."""
    monkeypatch.setattr(dashboard, "REFRESH_INTERVAL_S", 0.05)
    monkeypatch.setattr(dashboard, "MAX_SESSIONS", 1)
    keeper = _keeper(tmp_path)
    routes = DashboardRoutes(
        _operations(OpenCodeController("opencode", "provider/model"), tmp_path),
        keeper,
        _META,
        _COOKIE,
    )
    frames = cast("AsyncGenerator[str, None]", routes.state_events(_sign_in(keeper)))
    assert await anext(frames) == "retry: 3000\n\n"
    assert "event: state" in await anext(frames)
    _sign_in(keeper)  # Another browser takes the only place.
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(frames), timeout=1)


@pytest.mark.asyncio
async def test_state_events_reacts_to_changes_and_keeps_refreshing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frames arrive at once, wake on publication, refresh and then finish."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState("run_1a2b", "ses_1a2b", tmp_path, "plan")
    controller._runs[run.run_id] = run
    keeper = _keeper(tmp_path)
    routes = DashboardRoutes(_operations(controller, tmp_path), keeper, _META, _COOKIE)
    frames = cast("AsyncGenerator[str, None]", routes.state_events(_sign_in(keeper)))
    try:
        started = time.monotonic()
        first = await asyncio.wait_for(anext(frames), timeout=1)
        assert first == "retry: 3000\n\n"
        assert time.monotonic() - started < 1

        initial = await asyncio.wait_for(anext(frames), timeout=1)
        assert _frame_id(initial) == controller.state_generation

        controller._notify(run)
        changed = await asyncio.wait_for(anext(frames), timeout=1)
        assert _frame_id(changed) > _frame_id(initial)

        monkeypatch.setattr(dashboard, "REFRESH_INTERVAL_S", 0.05)
        refreshed = await asyncio.wait_for(anext(frames), timeout=1)
        assert _frame_id(refreshed) == _frame_id(changed)

        await controller.close()
        final: list[str] = []
        for _ in range(3):
            try:
                final.append(await asyncio.wait_for(anext(frames), timeout=1))
            except StopAsyncIteration:
                break
        else:
            pytest.fail("event generator did not finish after close")
        assert final
        assert _event_data(final[-1])["service"]["closing"] is True
    finally:
        await frames.aclose()


def test_inspect_run_windows_activity_around_the_cursor(tmp_path: Path) -> None:
    """Cursors, eviction gaps and limits select the intended activity window."""
    controller = OpenCodeController("opencode", "provider/model")
    activity: list[dict[str, Any]] = [
        {"seq": seq, "at": float(seq), "type": "tool", "data": {}}
        for seq in range(100, 350)
    ]
    controller._runs["run_2b3c"] = RunState(
        "run_2b3c",
        "ses_2b3c",
        tmp_path,
        "plan",
        activity=activity,
        activity_base=100,
    )

    latest = controller.inspect_run("run_2b3c")
    assert latest["activity_start"] == 150
    assert latest["activity_cursor"] == 350
    assert latest["activity_gap"] is False
    assert [entry["seq"] for entry in latest["activity"]] == list(range(150, 350))

    later = controller.inspect_run("run_2b3c", cursor=300)
    assert [entry["seq"] for entry in later["activity"]] == list(range(300, 350))

    behind = controller.inspect_run("run_2b3c", cursor=40)
    assert behind["activity_start"] == 100
    assert behind["activity_gap"] is True
    assert len(behind["activity"]) == 200

    beyond = controller.inspect_run("run_2b3c", cursor=999)
    assert beyond["activity"] == []
    assert beyond["activity_cursor"] == 350

    capped = controller.inspect_run("run_2b3c", activity_limit=10)
    assert capped["activity_start"] == 340
    assert len(capped["activity"]) == 10


def test_inspect_run_tails_the_output(tmp_path: Path) -> None:
    """The output tail is bounded and reports absolute offsets and totals."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_3c4d",
        "ses_3c4d",
        tmp_path,
        "plan",
        result="b" * 30_000,
        output_base=1000,
    )
    controller._runs[run.run_id] = run

    detail = controller.inspect_run("run_3c4d")
    assert detail["output_tail"] == run.result[-20_000:]
    assert len(detail["output_tail"]) == 20_000
    assert detail["output_tail_offset"] == 11_000
    assert detail["output_total"] == 31_000

    none = controller.inspect_run("run_3c4d", output_tail_chars=0)
    assert none["output_tail"] == ""
    assert none["output_tail_offset"] == 31_000
    assert none["output_total"] == 31_000


def test_inspect_run_returns_detached_copies(tmp_path: Path) -> None:
    """Returned permission and activity entries cannot mutate the run."""
    controller = OpenCodeController("opencode", "provider/model")
    run = RunState(
        "run_4d5e",
        "ses_4d5e",
        tmp_path,
        "plan",
        activity=[{"seq": 0, "at": 1.0, "type": "tool", "data": {}}],
        pending_permissions={"perm_1": {"id": "perm_1", "action": "ask"}},
    )
    controller._runs[run.run_id] = run

    detail = controller.inspect_run("run_4d5e")
    detail["permissions"][0]["id"] = "mutated"
    detail["activity"][0]["type"] = "mutated"
    assert run.pending_permissions["perm_1"]["id"] == "perm_1"
    assert run.activity[0]["type"] == "tool"

    with pytest.raises(ValueError, match="unknown run_id"):
        controller.inspect_run("run_missing")


@pytest.mark.asyncio
async def test_started_dashboard_serves_the_login_link(tmp_path: Path) -> None:
    """A real listener publishes a working single-use link and authenticates reads."""
    deploy = tmp_path / "deploy"
    deploy.mkdir(mode=0o700)
    controller = OpenCodeController("opencode", "provider/model")
    running = await start_dashboard(
        _operations(controller, tmp_path), port=0, state_dir=deploy, version="t"
    )
    canonical = f"http://{dashboard.DASHBOARD_HOST}:{running.port}"
    try:
        assert running.url == f"{canonical}/"
        link = (await asyncio.to_thread(_read, running.login_url_path)).strip()
        assert link.startswith(f"{running.url}login?nonce=")
        # Connect by address, but name the canonical host: aliases only redirect.
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{running.port}",
            headers={"host": f"{dashboard.DASHBOARD_HOST}:{running.port}"},
            follow_redirects=False,
        ) as client:
            response = await client.get("/login", params={"nonce": _nonce(link)})
            assert response.status_code == 303
            assert response.headers["location"] == "/"
            assert response.headers["set-cookie"].startswith(
                f"{session_cookie_name(running.port)}="
            )
            state = await client.get("/api/state")
            assert state.status_code == 200
            meta = _json(state)["dashboard"]
            assert meta["version"] == "t"
            # The answer form shows what Dismiss will tell the agent.
            assert meta["dismiss_message"] == DEFAULT_DISMISS_MESSAGE
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{running.port}", follow_redirects=False
        ) as addressed:
            redirected = await addressed.get("/")
        assert redirected.status_code == 308
        assert redirected.headers["location"] == f"{canonical}/"
    finally:
        await controller.close()
        await running.stop()


@pytest.mark.asyncio
async def test_stopping_with_an_open_event_stream_is_prompt(tmp_path: Path) -> None:
    """Shutdown reaches an open event stream without hanging the process."""
    deploy = tmp_path / "deploy"
    deploy.mkdir(mode=0o700)
    controller = OpenCodeController("opencode", "provider/model")
    running = await start_dashboard(
        _operations(controller, tmp_path), port=0, state_dir=deploy, version="t"
    )
    first_frame = asyncio.Event()
    reader: asyncio.Task[None] | None = None
    stopped_in = 0.0

    async def read_stream(client: httpx.AsyncClient) -> None:
        async with client.stream("GET", "/api/events") as response:
            assert response.status_code == 200
            async for _line in response.aiter_lines():
                first_frame.set()

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{running.port}",
            headers={"host": f"{dashboard.DASHBOARD_HOST}:{running.port}"},
            timeout=5.0,
        ) as client:
            link = (await asyncio.to_thread(_read, running.login_url_path)).strip()
            login = await client.get("/login", params={"nonce": _nonce(link)})
            assert login.status_code == 303
            reader = asyncio.create_task(read_stream(client))
            await asyncio.wait_for(first_frame.wait(), timeout=5)
            started = time.monotonic()
            await controller.close()
            await running.stop()
            stopped_in = time.monotonic() - started
            assert stopped_in < 3
            await asyncio.wait_for(reader, timeout=3)
    finally:
        # Both calls are idempotent; repeating them covers a failure before the
        # explicit shutdown above without leaving a listener behind.
        await controller.close()
        await running.stop()
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader
    assert reader is not None
    assert reader.done()
    assert stopped_in < 3


@pytest.mark.asyncio
async def test_stop_removes_the_login_link(tmp_path: Path) -> None:
    """Stopping the service revokes sessions and deletes the login link."""
    deploy = tmp_path / "deploy"
    deploy.mkdir(mode=0o700)
    controller = OpenCodeController("opencode", "provider/model")
    running = await start_dashboard(
        _operations(controller, tmp_path), port=0, state_dir=deploy, version="t"
    )
    try:
        assert await asyncio.to_thread(_exists, running.login_url_path)
    finally:
        await controller.close()
        await running.stop()
    assert await asyncio.to_thread(_exists, running.login_url_path) is False


@pytest.mark.asyncio
async def test_a_busy_port_fails_and_removes_the_stale_link(tmp_path: Path) -> None:
    """A port that cannot be bound is an OSError and starts no server task."""
    deploy = tmp_path / "deploy"
    deploy.mkdir(mode=0o700)
    stale = deploy / dashboard.LOGIN_URL_FILENAME
    await asyncio.to_thread(
        _write, stale, "http://subagents.localhost:1/login?nonce=stale\n"
    )
    controller = OpenCodeController("opencode", "provider/model")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = int(listener.getsockname()[1])
    try:
        with pytest.raises(OSError, match="Address already in use"):
            await start_dashboard(
                _operations(controller, tmp_path),
                port=port,
                state_dir=deploy,
                version="t",
            )
    finally:
        listener.close()
    assert await asyncio.to_thread(_exists, stale) is False
    leftover = [
        task for task in asyncio.all_tasks() if task.get_name() == "subagents-dashboard"
    ]
    assert leftover == []


@pytest.mark.asyncio
async def test_a_busy_ipv6_loopback_port_fails_and_leaves_ipv4_free(
    tmp_path: Path,
) -> None:
    """A stolen ::1 port is fatal, and the temporary IPv4 bind is released."""
    if not socket.has_ipv6:
        pytest.skip("IPv6 is unavailable")
    deploy = tmp_path / "deploy"
    deploy.mkdir(mode=0o700)
    controller = OpenCodeController("opencode", "provider/model")
    blocker = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        try:
            blocker.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind(("::1", 0))
            blocker.listen()
        except OSError:
            pytest.skip("IPv6 loopback cannot be bound")
        port = int(blocker.getsockname()[1])
        if not _free_on_ipv4(port):
            pytest.skip("the IPv6 loopback port is also taken on IPv4")
        with pytest.raises(OSError, match="Address already in use"):
            await start_dashboard(
                _operations(controller, tmp_path),
                port=port,
                state_dir=deploy,
                version="t",
            )
        assert _free_on_ipv4(port)
    finally:
        blocker.close()


def test_bind_loopback_shares_one_port_across_families() -> None:
    """Ephemeral binding uses one port for every family it can bind."""
    sockets = dashboard._bind_loopback(0)
    try:
        ports = {int(sock.getsockname()[1]) for sock in sockets}
        families = {sock.family for sock in sockets}
        assert len(sockets) in {1, 2}
        assert len(ports) == 1
        assert socket.AF_INET in families
        if len(sockets) == 2:
            assert families == {socket.AF_INET, socket.AF_INET6}
        else:
            assert families == {socket.AF_INET}
    finally:
        for sock in sockets:
            sock.close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("8095", 8095),
        ("0", None),
        ("70000", None),
        ("abc", None),
    ],
)
def test_dashboard_port_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    raw: str | None,
    expected: int | None,
) -> None:
    """A TCP port enables the dashboard, 0 turns it off, and nonsense is logged."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    if raw is None:
        monkeypatch.delenv("OPENCODE_SUBAGENTS_DASHBOARD_PORT", raising=False)
    else:
        monkeypatch.setenv("OPENCODE_SUBAGENTS_DASHBOARD_PORT", raw)
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        assert server._dashboard_port() == expected
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    invalid = raw in {"70000", "abc"}
    if invalid:
        assert errors
        assert "OPENCODE_SUBAGENTS_DASHBOARD_PORT" in errors[0].getMessage()
    else:
        assert not errors


@pytest.mark.asyncio
async def test_starting_the_dashboard_is_optional_and_survives_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """A disabled or failing dashboard never takes the MCP service down."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    monkeypatch.setattr(server, "DASHBOARD_PORT", None)
    assert await server._start_dashboard() is None

    async def busy_port(*_args: object, **_kwargs: object) -> object:
        msg = "port busy"
        raise OSError(msg)

    monkeypatch.setattr(server, "DASHBOARD_PORT", 8095)
    monkeypatch.setattr(server, "start_dashboard", busy_port)
    with caplog.at_level(logging.ERROR):
        assert await server._start_dashboard() is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("dashboard failed to start" in message for message in messages)


@pytest.mark.asyncio
async def test_sign_ins_are_kept_for_one_database_and_only_beside_an_open_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Over stdio the sign-in protects the runs alone, so it ends with the server."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    kept: list[object] = []

    async def start(*_args: object, **options: object) -> object:
        kept.append(options["sessions_path"])
        raise OSError

    def run(*_args: object, **_options: object) -> None:
        """Serve nothing."""

    def close(serving: Coroutine[Any, Any, None]) -> None:
        serving.close()

    monkeypatch.setattr(server, "DASHBOARD_PORT", 8095)
    monkeypatch.setattr(server, "start_dashboard", start)
    monkeypatch.setattr(server, "STATE_PATH", tmp_path / "one.sqlite3")
    monkeypatch.setattr(server, "_mcp_url", None)
    monkeypatch.setattr(server.mcp, "run", run)
    monkeypatch.setattr(server, "_refresh_profiles", run)
    monkeypatch.setattr(server.asyncio, "run", close)
    server.serve("stdio")
    await server._start_dashboard()
    server.serve("streamable-http", "::1", 8090)
    assert server._mcp_url == "http://[::1]:8090/mcp"
    await server._start_dashboard()
    assert kept == [None, tmp_path / "one.sqlite3.sign-ins.json"]
