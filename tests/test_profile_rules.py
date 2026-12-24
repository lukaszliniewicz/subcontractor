# pyright: reportPrivateUsage=false
"""What managed profiles may do, and which MCP tools they get."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import sqlite3
from contextlib import closing
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from subcontractor.profile_rules import normalise_mcp, permission_rules
from subcontractor.profile_store import ProfileStore

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType

_RULE = re.compile(r"  - action: (.+)\n    resource: (.+)\n    effect: (\w+)\n")
# The front matter that versions before 0.12.0 wrote for a read-only profile.
_OLD_RULES = """permissions:
  - action: edit
    resource: '*'
    effect: deny
  - action: execute
    resource: '*'
    effect: deny
  - action: shell
    resource: '*'
    effect: deny
"""


@pytest.fixture
def server() -> ModuleType:
    """The server module, imported once the test's environment is in place."""
    return importlib.import_module("subcontractor.server")


def _effect(document: str, action: str, resource: str = "*") -> str:
    """Decide as OpenCode does: the last matching rule, or else allow."""
    result = "allow"
    for raw_action, raw_resource, effect in _RULE.findall(document):
        if fnmatchcase(action, json.loads(raw_action)) and fnmatchcase(
            resource, json.loads(raw_resource)
        ):
            result = effect
    return result


def _document(tmp_path: Path, **options: Any) -> str:  # noqa: ANN401
    store = ProfileStore(tmp_path / "agent")
    store.create("probe", "Probe", "Look", **options)
    return (tmp_path / "agent" / "mcp-probe.md").read_text()


def _make_old(store: ProfileStore, name: str) -> Path:
    """Turn a profile into what an earlier version left behind."""
    path = store.agent_dir / f"{name}.md"
    text = path.read_text()
    start, end = text.index("permissions:\n"), text.index("---\n", 4)
    path.write_text(text[:start] + _OLD_RULES + text[end:])
    records = store._read()
    records[name].pop("mcp")
    records[name]["sha256"] = _checksum(path)
    store._write(records)
    return path


def _checksum(path: Path) -> str:
    """Checksum of a file as the manifest records it."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("action", "resource", "effect"),
    [
        ("read", "src/main.py", "allow"),
        ("read", ".env", "ask"),
        ("read", "app/.env.local", "ask"),
        ("read", ".env.example", "allow"),
        ("grep", "*", "allow"),
        ("webfetch", "https://example.org", "allow"),
        ("question", "*", "allow"),
        ("external_directory", "/elsewhere/*", "allow"),
        ("subagent", "explore", "allow"),
        ("subagent", "general", "deny"),
        ("edit", "src/main.py", "deny"),
        ("shell", "ls", "deny"),
        ("execute", "*", "deny"),
        # Tools that OpenCode has besides the usual ones, and MCP tools.
        ("opencode_session_create", "*", "deny"),
        ("generate_image", "*", "deny"),
        ("mail_send_message", "*", "deny"),
        ("mail_list_messages", "*", "deny"),
    ],
)
def test_read_only_profile_allows_only_reading(
    tmp_path: Path, action: str, resource: str, effect: str
) -> None:
    """Whatever is not named as reading is denied, MCP tools included."""
    assert _effect(_document(tmp_path), action, resource) == effect


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize("mcp", [None, [], ["mail/list_*"]])
def test_mcp_tools_are_never_offered_without_execute(
    *, read_only: bool, mcp: list[str] | None
) -> None:
    """Denying execute alone makes OpenCode send every MCP tool in full."""
    rules = permission_rules(read_only=read_only, mcp=mcp)
    text = "".join(
        f"  - action: {json.dumps(rule.action)}\n"
        f"    resource: {json.dumps(rule.resource)}\n    effect: {rule.effect}\n"
        for rule in rules
    )
    for tool in ("mail_list_messages", "mail_send", "other_get"):
        if _effect(text, tool) == "allow":
            assert _effect(text, "execute") == "allow"


def test_named_tools_are_allowed_and_nothing_else_of_their_server(
    tmp_path: Path,
) -> None:
    """A read-only profile gets the tools it names, through execute."""
    document = _document(tmp_path, mcp=["home-mail/list_*", "docs/get_page"])
    expected = {
        "execute": "allow",
        "home-mail_list_messages": "allow",
        "home-mail_send_message": "deny",
        "docs_get_page": "allow",
        "docs_get_pages": "deny",
        "docs-private_get_page": "deny",
        "other_list_things": "deny",
        "edit": "deny",
        "shell": "deny",
    }
    assert {name: _effect(document, name) for name in expected} == expected
    resource = "opencode_read_mcp_resource"
    assert _effect(document, resource, "docs:page://guide") == "allow"
    assert _effect(document, resource, "docs-private:page://guide") == "deny"
    assert _effect(document, "opencode_list_mcp_resources", "docs") == "allow"
    assert _effect(document, "opencode_list_mcp_resources", "other") == "deny"


def test_writing_profile_can_be_limited_to_chosen_servers(tmp_path: Path) -> None:
    """It keeps its working tools, but only the named servers."""
    document = _document(tmp_path, read_only=False, mcp=["my.docs", "mail/get_*"])
    expected = {
        "my_docs_anything": "allow",
        "mail_get_message": "allow",
        "mail_send_message": "deny",
        "other_anything": "deny",
        "external_directory": "allow",
        "opencode_session_create": "deny",
    }
    assert {name: _effect(document, name) for name in expected} == expected


@pytest.mark.parametrize("mcp", [[], ["mail"]])
def test_limiting_mcp_does_not_lift_other_restrictions(
    tmp_path: Path, mcp: list[str]
) -> None:
    """A profile's rules override opencode.json, so they must say no more."""
    document = _document(tmp_path, read_only=False, mcp=mcp)
    ruled = [json.loads(action) for action, _, _ in _RULE.findall(document)]
    for action in ("edit", "shell", "read", "skill", "subagent", "webfetch", "execute"):
        assert not any(fnmatchcase(action, pattern) for pattern in ruled)


def test_writing_profile_without_a_choice_keeps_normal_permissions(
    tmp_path: Path,
) -> None:
    """Existing implementation profiles do not change."""
    assert "permissions:" not in _document(tmp_path, read_only=False)


def test_writing_profile_can_have_no_mcp_tools(tmp_path: Path) -> None:
    """An empty list means no MCP access at all."""
    document = _document(tmp_path, read_only=False, mcp=[])
    assert _effect(document, "mail_get_message") == "deny"
    assert _effect(document, "opencode_read_mcp_resource", "mail:x") == "deny"


@pytest.mark.parametrize(
    ("value", "read_only", "expected"),
    [
        (None, True, None),
        ([], True, []),
        (["*"], False, None),
        (["b", " a/x ", "b/y", "a/x"], False, ["a/x", "b"]),
        (["a/*"], False, ["a"]),
        (["a/get_*", "a/get_*"], True, ["a/get_*"]),
        # Not the whole server: "send" has no _.
        (["a/*_*"], False, ["a/*_*"]),
    ],
)
def test_mcp_choice_is_normalised(
    value: list[str] | None, *, read_only: bool, expected: list[str] | None
) -> None:
    """Duplicates and tools of a whole server that is listed are dropped."""
    assert normalise_mcp(value, read_only=read_only) == expected


@pytest.mark.parametrize(
    "value", [["a"], ["a/*"], ["a/**"], ["a/*_*"], ["*"], ["b/x", "a"]]
)
def test_read_only_profile_must_name_its_tools(value: list[str]) -> None:
    """All tools of a server may include ones that change things."""
    with pytest.raises(ValueError, match="read-only profile cannot have all tools"):
        normalise_mcp(value, read_only=True)


@pytest.mark.parametrize(
    "value",
    [
        *("a", [1], [""], ["/x"], ["a/"], ["*/x"], ["a?/x"], ["a/x y"], ["a/b/c"]),
        *(["a\nb"], ["*", ""], ["*", "bad name!"]),
        # These would match OpenCode's own permissions.
        *(["opencode/*_mcp_resource"], ["external/directory"], ["generate/image"]),
        *(["machine/forward"], ["opencode.session/create"]),
    ],
)
def test_malformed_mcp_entries_are_refused(value: object) -> None:
    """Nothing that could widen a rule or break the file gets through."""
    with pytest.raises(ValueError, match=r"mcp|MCP"):
        normalise_mcp(value, read_only=False)


def test_update_keeps_replaces_and_checks_mcp(tmp_path: Path) -> None:
    """An omitted field is kept, also when the profile becomes read-only."""
    store = ProfileStore(tmp_path / "agent")
    store.create("probe", "Probe", "Look", read_only=False, mcp=["mail"])
    store.update("probe", expected_revision=1, steps=9)
    assert store.get("probe")["mcp"] == ["mail"]
    with pytest.raises(ValueError, match="cannot have all tools of 'mail'"):
        store.update("probe", expected_revision=2, read_only=True)
    store.update("probe", expected_revision=2, read_only=True, mcp=["mail/get_*"])
    assert store.list()[0]["mcp"] == ["mail/get_*"]
    store.update("probe", expected_revision=3, mcp=[])
    assert store.get("probe")["mcp"] == []
    store.update("probe", expected_revision=4, read_only=False, mcp=["*"])
    assert store.get("probe")["mcp"] is None


def test_refresh_renews_only_profiles_with_old_rules(tmp_path: Path) -> None:
    """An upgrade fixes read-only profiles without any action by their owner."""
    store = ProfileStore(tmp_path / "agent")
    store.create("old", "Old", "Look", model="provider/model", steps=7)
    store.create("new", "New", "Look")
    path = _make_old(store, "mcp-old")
    assert [item["outdated"] for item in store.list()] == [False, True]
    assert store.get("old")["mcp"] is None

    result = ProfileStore(tmp_path / "agent").refresh()

    assert result == {"refreshed": ["mcp-old"], "in_use": [], "failed": []}
    assert _effect(path.read_text(), "mail_send_message") == "deny"
    renewed = store.get("old")
    assert (renewed["revision"], renewed["steps"]) == (2, 7)
    assert renewed["model"] == "provider/model"
    assert store.get("new")["revision"] == 1
    assert store.refresh()["refreshed"] == []


def test_refresh_leaves_used_and_edited_profiles_alone(tmp_path: Path) -> None:
    """Neither a run's rules nor somebody's own edits change under them."""
    store = ProfileStore(tmp_path / "agent")
    for name in ("used", "edited"):
        store.create(name, name, "Look")
    used = _make_old(store, "mcp-used")
    before = used.read_bytes()
    assert store.reserve_use("mcp-used") is not None
    edited = tmp_path / "agent" / "mcp-edited.md"
    edited.write_text("my own version")

    result = store.refresh()

    assert result == {
        "refreshed": [],
        "in_use": ["mcp-used"],
        "failed": ["mcp-edited"],
    }
    assert used.read_bytes() == before
    assert edited.read_text() == "my own version"
    assert [item["outdated"] for item in store.list()] == [False, True]


def test_refresh_does_not_release_a_recent_reservation(tmp_path: Path) -> None:
    """Another service may be continuing the run whose record says it ended."""
    store = ProfileStore(tmp_path / "agent")
    store.create("used", "Used", "Look")
    _make_old(store, "mcp-used")
    state = tmp_path / "runs.sqlite3"
    run = {
        "run_id": "run_1",
        "session_id": "ses_1",
        "agent": "mcp-used",
        "phase": "completed",
    }
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("CREATE TABLE runs (run_id TEXT, payload TEXT)")
        db.execute("INSERT INTO runs VALUES ('run_1', ?)", (json.dumps(run),))
    use = store.reserve_use("mcp-used")
    assert use is not None
    use.bind("run_1", "ses_1", state)
    assert store.refresh()["in_use"] == ["mcp-used"]
    with closing(sqlite3.connect(store.uses_path)) as db, db:
        db.execute("UPDATE profile_uses SET created_at = created_at - 3600")
    assert store.refresh()["refreshed"] == ["mcp-used"]


def test_service_start_refreshes_unless_mutations_are_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: ModuleType
) -> None:
    """A staged rollout can keep the shared files as they are."""
    store = ProfileStore(tmp_path / "agent")
    store.create("old", "Old", "Look")
    _make_old(store, "mcp-old")
    started: list[int] = []

    def run(**_: object) -> None:
        started.append(store.get("old")["revision"])

    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server.mcp, "run", run)
    monkeypatch.setattr(server, "PROFILE_MUTATIONS_ENABLED", False)
    server.main(["--transport", "stdio"])
    monkeypatch.setattr(server, "PROFILE_MUTATIONS_ENABLED", True)
    server.main(["--transport", "stdio"])
    assert started == [1, 2]


def test_service_starts_although_profiles_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: ModuleType
) -> None:
    """A damaged manifest must not take the whole service down."""
    store = ProfileStore(tmp_path / "agent")
    store.manifest.write_text("{}")
    store.manifest.chmod(0o600)
    started: list[bool] = []

    def run(**_: object) -> None:
        started.append(True)

    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(server.mcp, "run", run)
    server.main(["--transport", "stdio"])
    assert started == [True]


def test_manifest_with_an_impossible_mcp_choice_is_corrupt(tmp_path: Path) -> None:
    """A read-only record cannot smuggle in a whole server."""
    store = ProfileStore(tmp_path / "agent")
    store.create("probe", "Probe", "Look")
    record = store._read()
    record["mcp-probe"]["mcp"] = ["mail"]
    store.manifest.write_bytes(store._serialize(record))
    with pytest.raises(ValueError, match="corrupt profile manifest entry"):
        store._read_file(store.manifest)


async def _create(
    server: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reply: AsyncMock,
    **options: Any,  # noqa: ANN401
) -> dict[str, Any]:
    controller = OpenCodeController("opencode", "provider/model")
    monkeypatch.setattr(controller, "_request", reply)
    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(server, "PROFILE_STORE", ProfileStore(tmp_path / "agent"))
    result: dict[str, Any] = json.loads(
        await server.create_profile("probe", "Probe", "Look", **options)
    )
    return result


def _servers(**states: str) -> AsyncMock:
    data = [{"name": k, "status": {"status": v}} for k, v in states.items()]
    request = httpx.Request("GET", "http://127.0.0.1:1/api/mcp")
    return AsyncMock(
        return_value=httpx.Response(200, json={"data": data}, request=request)
    )


@pytest.mark.asyncio
async def test_create_profile_warns_about_servers_it_cannot_find(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A misspelt name would otherwise leave a profile without its tools."""
    reply = _servers(mail="connected", docs="failed")
    result = await _create(
        server,
        monkeypatch,
        tmp_path,
        reply,
        mcp=["mail/get_*", "docs/get_*", "mial/get_*"],
    )
    assert result["ok"] is True
    assert "docs is failed" in result["warning"]
    assert "no server is named mial" in result["warning"]
    assert "mail is" not in result["warning"]


@pytest.mark.asyncio
async def test_create_profile_warns_when_a_rule_reaches_another_server(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The tools of my.docs and my_docs have the same names in OpenCode's rules."""
    names = ("my.docs", "my_docs", "my_docs_old", "my_documents", "docs")
    reply = _servers(**dict.fromkeys(names, "connected"))
    result = await _create(
        server, monkeypatch, tmp_path, reply, mcp=["my.docs/get_page"]
    )
    assert "rules for my.docs can also match tools of my_docs;" in result["warning"]
    assert "rules for my.docs can also match tools of my_docs_old" in result["warning"]
    assert "tools of my_documents" not in result["warning"]
    assert "tools of docs" not in result["warning"]
    whole = await _create(
        server, monkeypatch, tmp_path / "b", reply, read_only=False, mcp=["my_docs"]
    )
    assert "rules for my_docs can also match tools of my_docs_old" in whole["warning"]


@pytest.mark.asyncio
async def test_create_profile_is_quiet_when_all_is_well(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No question to OpenCode without servers, no warning for connected ones."""
    reply = _servers(mail="connected")
    result = await _create(server, monkeypatch, tmp_path / "a", reply)
    assert result["ok"] is True
    reply.assert_not_awaited()
    result = await _create(
        server, monkeypatch, tmp_path / "b", reply, mcp=["mail/get_*"]
    )
    assert result == {
        "ok": True,
        "name": "mcp-probe",
        "revision": 1,
        "mcp": ["mail/get_*"],
        "managed": True,
    }


@pytest.mark.asyncio
async def test_create_profile_survives_an_unreachable_opencode(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The profile exists, so the reply must not call it a failure."""
    reply = AsyncMock(side_effect=httpx.ConnectError("refused"))
    result = await _create(server, monkeypatch, tmp_path, reply, mcp=["mail/get_*"])
    assert result["ok"] is True
    assert "could not check the MCP servers" in result["warning"]
    refused = await _create(server, monkeypatch, tmp_path / "b", reply, mcp=["mail"])
    assert refused["ok"] is False
    assert "read-only profile cannot have all tools" in refused["error"]
