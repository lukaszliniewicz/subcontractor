# pyright: reportPrivateUsage=false
"""Durable model allowlists, per-run overrides, and owned reusable profiles."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.model_policy import ModelPolicy, model_body, validate_model
from subcontractor.profile_store import ProfileStore
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path

DEEPSEEK = "opencode-go/deepseek-v4.1-flash"
MUSE = "opencode-go/muse-spark-1.3-contributor"
OTHER = "example/alternate-1"


class Response:
    """Lightweight v2 response envelope for model-selection tests."""

    def __init__(self, data: object) -> None:
        """Keep native API JSON."""
        self.data = data

    def json(self) -> object:
        """Return the decoded envelope."""
        return self.data


def test_model_policy_persistence_revision_and_host_ceiling(tmp_path: Path) -> None:
    """Settings survive controller restarts and reject stale or prohibited edits."""
    db = RunStore(tmp_path / "private" / "runs.sqlite3")
    policy = ModelPolicy(db, DEEPSEEK, [DEEPSEEK, MUSE], [DEEPSEEK, MUSE, OTHER])
    assert policy.select(None) == DEEPSEEK
    assert policy.select(MUSE) == MUSE
    assert policy.select(None, MUSE) == MUSE
    changed = policy.configure(default_model=MUSE, expected_revision=0)
    assert changed["revision"] == 1
    assert changed["default_model"] == MUSE
    reloaded = ModelPolicy(db, DEEPSEEK, [DEEPSEEK], [DEEPSEEK, MUSE, OTHER])
    assert reloaded.select(None) == MUSE
    with pytest.raises(ValueError, match="stale"):
        reloaded.configure(allowed_models=[DEEPSEEK], expected_revision=0)
    with pytest.raises(ValueError, match="outside"):
        reloaded.configure(
            allowed_models=[DEEPSEEK, "another/model"], default_model=DEEPSEEK
        )
    with pytest.raises(ValueError, match="belong"):
        reloaded.configure(allowed_models=[DEEPSEEK])
    reloaded.configure(allowed_models=[DEEPSEEK, OTHER], default_model=OTHER)
    final = ModelPolicy(db, DEEPSEEK, [DEEPSEEK], [DEEPSEEK, MUSE, OTHER])
    assert final.default == OTHER
    assert final.select(DEEPSEEK) == DEEPSEEK
    with pytest.raises(ValueError, match="not allowed"):
        final.select(MUSE)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "noslash",
        "no/",
        "/missing",
        " ../model",
        "vendor/hello world",
        "vendor/x\nEvil",
    ],
)
def test_model_identifiers_fail_closed(bad: str) -> None:
    """Reject malformed IDs before writing any policy or contacting OpenCode."""
    with pytest.raises(ValueError, match="provider/model"):
        validate_model(bad)


def test_variant_model_ref() -> None:
    """Provider/model#variant converts into the native v2 object."""
    assert model_body("vendor/alpha-1#long") == {
        "providerID": "vendor",
        "id": "alpha-1",
        "variant": "long",
    }


@pytest.mark.asyncio
async def test_explicit_model_is_sent_and_persisted_and_switches_later_turns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Creation and switch use native model refs, without mutating other runs."""
    db = tmp_path / "persist" / "runs.sqlite3"
    c = OpenCodeController(
        "opencode", DEEPSEEK, state_path=db, allowed_models=[DEEPSEEK, MUSE]
    )
    captured: list[tuple[str, str, dict[str, Any]]] = []

    async def native(method: str, path: str, **kwargs: Any) -> Response:  # noqa: ANN401
        captured.append((method, path, kwargs))
        if method == "POST" and path == "/api/session":
            return Response({"data": {"id": "ses_model"}})
        if method == "POST" and path == "/api/session/ses_model/model":
            return Response({"data": {"accepted": True}})
        msg = f"unexpected call: {method} {path}"
        raise AssertionError(msg)

    monkeypatch.setattr(c, "_ensure_server", AsyncMock())
    monkeypatch.setattr(c, "_request", native)
    monkeypatch.setattr(c, "_post_prompt", AsyncMock(return_value={}))
    run = await c.start("test model", tmp_path, "plan", 0, model=MUSE)
    assert run["ok"] is True
    assert run["model"] == MUSE
    assert c.list_runs()[0]["model"] == MUSE
    assert captured[0][2]["body"]["model"] == {
        "providerID": "opencode-go",
        "id": "muse-spark-1.3-contributor",
    }
    switched = await c.switch_run_model(cast("str", run["run_id"]), DEEPSEEK)
    assert switched["ok"] is True
    assert switched["next_turn_only"] is True
    assert captured[-1][2]["body"] == {"model": model_body(DEEPSEEK)}
    assert c.get(cast("str", run["run_id"]))["model"] == DEEPSEEK
    restored = OpenCodeController(
        "opencode",
        DEEPSEEK,
        state_path=db,
        allowed_models=[DEEPSEEK, MUSE],
    )
    assert restored.get(cast("str", run["run_id"]))["model"] == DEEPSEEK


@pytest.mark.asyncio
async def test_switch_rejects_disallowed_or_cancelled_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forbidden selections and cancellation cannot create backend side effects."""
    c = OpenCodeController("opencode", DEEPSEEK, allowed_models=[DEEPSEEK])
    run = RunState(
        "run_cancelled",
        "ses_cancelled",
        tmp_path,
        "plan",
        phase="cancel_unconfirmed",
        cancel_requested=True,
    )
    c._runs[run.run_id] = run
    request = AsyncMock()
    monkeypatch.setattr(c, "_request", request)
    with pytest.raises(ValueError, match="not allowed"):
        await c.switch_run_model(run.run_id, MUSE)
    with pytest.raises(ValueError, match="stopped or stopping"):
        await c.switch_run_model(run.run_id, DEEPSEEK)
    request.assert_not_awaited()


def test_managed_profiles_round_trip_with_revision_protection(tmp_path: Path) -> None:
    """Create/update/delete shared profiles without clobbering unmanaged files."""
    folder = tmp_path / "agent"
    folder.mkdir()
    unmanaged = folder / "team-reviewer.md"
    unmanaged.write_text("---\nmode: primary\n---\nDo not touch.")
    store = ProfileStore(folder)
    created = store.create(
        "reviewer",
        "Adversarial reviewer: don't overwrite existing files",
        "Inspect sources, cite concrete line numbers, do not write.",
        model=MUSE,
    )
    assert created["name"] == "mcp-reviewer"
    assert created["revision"] == 1
    document = (folder / "mcp-reviewer.md").read_text()
    assert "effect: deny" in document
    assert (
        'description: "Adversarial reviewer: don\'t overwrite existing files"'
        in document
    )
    assert f'model: "{MUSE}"' in document
    assert store.get("reviewer")["model"] == MUSE
    assert store.list()[0]["healthy"] is True
    other_instance = ProfileStore(folder)
    updated = other_instance.update(
        "mcp-reviewer",
        expected_revision=1,
        instructions="Another version, still read-only.",
        clear_model=True,
    )
    assert updated["revision"] == 2
    assert store.get("reviewer")["model"] is None
    assert "model:" not in (folder / "mcp-reviewer.md").read_text()
    with pytest.raises(ValueError, match="stale"):
        store.update("reviewer", expected_revision=1, description="Conflict")
    with pytest.raises(ValueError, match="confirm"):
        store.delete("reviewer", expected_revision=2)
    assert other_instance.delete("reviewer", expected_revision=2, confirm=True)[
        "deleted"
    ]
    assert not (folder / "mcp-reviewer.md").exists()
    assert unmanaged.read_text().endswith("Do not touch.")
    assert store.list() == []


def test_unmanaged_and_externally_changed_profiles_are_protected(
    tmp_path: Path,
) -> None:
    """Never adopt or overwrite a user's existing OpenCode profile."""
    folder = tmp_path / "agent"
    folder.mkdir()
    store = ProfileStore(folder)
    foreign = folder / "mcp-foreign.md"
    foreign.write_text("Hand-written profile; never overwrite me.")
    with pytest.raises(FileExistsError):
        store.create("foreign", "test", "instructions")
    with pytest.raises(ValueError, match="unmanaged"):
        store.delete("foreign", expected_revision=1, confirm=True)
    store.create("native-review", "read-only review", "Read and report")
    managed_path = folder / "mcp-native-review.md"
    managed_path.write_text("changed outside the MCP")
    assert store.list()[0]["healthy"] is False
    with pytest.raises(ValueError, match="changed outside"):
        store.update("native-review", expected_revision=1, description="Nope")
    with pytest.raises(ValueError, match="changed outside"):
        store.delete("native-review", expected_revision=1, confirm=True)


@pytest.mark.parametrize(
    "name", ["../evil", "mcp-/bad", "UPPER", "mcp-.hidden", "a" * 100]
)
def test_profile_name_is_path_safe(tmp_path: Path, name: str) -> None:
    """Reject slashes, malformed names and very long profile identifiers."""
    store = ProfileStore(tmp_path / "agent")
    with pytest.raises(ValueError, match="profile name"):
        store.create(name, "description", "instructions")


@pytest.mark.asyncio
async def test_model_controls_and_profile_crud_over_mcp_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Configuration/profile tools operate on isolated private state and files."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "server" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415 - fixture imports the live facade under test

    c = OpenCodeController(
        "opencode",
        DEEPSEEK,
        state_path=tmp_path / "data" / "runs.sqlite3",
        allowed_models=[DEEPSEEK, MUSE],
    )
    store = ProfileStore(tmp_path / "agents")
    monkeypatch.setattr(server, "controller", c)
    monkeypatch.setattr(server, "PROFILE_STORE", store)
    monkeypatch.setattr(
        c,
        "available_models",
        AsyncMock(return_value=[{"model": DEEPSEEK}, {"model": MUSE}]),
    )
    state = json.loads(await server.list_models(include_available=False))
    assert state["allowed_models"] == sorted([DEEPSEEK, MUSE])
    assert state["providers"] == {"opencode-go": 2}
    result = json.loads(
        await server.configure_models(default_model=MUSE, expected_revision=0)
    )
    assert result["ok"] is True
    assert result["default_model"] == MUSE
    stale = json.loads(
        await server.configure_models(default_model=DEEPSEEK, expected_revision=0)
    )
    assert stale["ok"] is False

    created = json.loads(
        await server.create_profile(
            "proof-reader",
            "Read-only test",
            "Review code and cite evidence",
        )
    )
    assert created["ok"] is True
    assert created["name"] == "mcp-proof-reader"
    fetched = json.loads(await server.get_profile("proof-reader"))
    assert fetched["instructions"] == "Review code and cite evidence"
    assert fetched["model"] is None
    amended = json.loads(
        await server.update_profile(
            "proof-reader", expected_revision=1, description="Revised description"
        )
    )
    assert amended["revision"] == 2
    deleted = json.loads(
        await server.delete_profile("proof-reader", expected_revision=2, confirm=True)
    )
    assert deleted["ok"]
    assert deleted["deleted"]
    assert json.loads(await server.list_profiles())["profiles"] == []


def test_profile_model_clear_conflict_and_explicit_write_permission(
    tmp_path: Path,
) -> None:
    """Conflicting updates must fail, and writable profiles require opt-in."""
    store = ProfileStore(tmp_path / "agent")
    store.create("builder", "Code change review", "Implement and test", read_only=False)
    doc = (tmp_path / "agent" / "mcp-builder.md").read_text()
    assert "permissions:" not in doc
    with pytest.raises(ValueError, match="not both"):
        store.update("builder", expected_revision=1, clear_model=True, model=MUSE)
    assert store.get("builder")["revision"] == 1


@pytest.mark.asyncio
async def test_two_profile_store_instances_reject_concurrent_creation(
    tmp_path: Path,
) -> None:
    """Cross-process-safe lock and O_EXCL prevent silent profile clobbering."""
    a = ProfileStore(tmp_path / "agent")
    b = ProfileStore(tmp_path / "agent")

    def create(store: ProfileStore) -> dict[str, Any] | str:
        try:
            return store.create("same-name", "A review agent", "Do not edit")
        except FileExistsError:
            return "exists"

    replies = await asyncio.gather(
        asyncio.to_thread(create, a),
        asyncio.to_thread(create, b),
    )
    assert len([x for x in replies if isinstance(x, dict)]) == 1
    assert len([x for x in replies if x == "exists"]) == 1
    assert len(a.list()) == 1


@pytest.mark.asyncio
async def test_unpinned_reusable_profile_inherits_saved_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Omitting a profile model must not freeze OpenCode's original default."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH",
        str(tmp_path / "module" / "runs.sqlite3"),
    )
    from subcontractor import server  # noqa: PLC0415

    directory = tmp_path / "profiles"
    ProfileStore(directory).create(
        "inheriting",
        "Uses the current MCP model",
        "Read source files and cite evidence, but do not edit.",
    )
    monkeypatch.setattr(server, "OPENCODE_AGENT_DIRS", (directory,))
    monkeypatch.setattr(server, "OPENCODE_CONFIG", tmp_path / "none.json")
    monkeypatch.setattr(server, "OPENCODE_CONFIG_JSONC", tmp_path / "none.jsonc")
    controller = OpenCodeController(
        "opencode", DEEPSEEK, allowed_models=[DEEPSEEK, MUSE]
    )
    controller.model_policy.configure(default_model=MUSE)
    monkeypatch.setattr(server, "controller", controller)

    assert await server._effective_model_for_agent("mcp-inheriting", None) == MUSE
    discovered = {
        "name": "mcp-inheriting",
        "mode": "primary",
        "model": DEEPSEEK,
    }
    shown = server._decorate_agent(discovered, {"mcp-inheriting"}, "config")
    assert shown["configured_model"] is None
    assert shown["effective_model"] == MUSE
    assert shown["launchable"] is True


@pytest.mark.asyncio
async def test_policy_change_during_startup_prevents_disallowed_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent policy reconfiguration is rechecked at session dispatch."""
    c = OpenCodeController("opencode", DEEPSEEK, allowed_models=[DEEPSEEK, MUSE])

    async def reconfigure_on_backend_start() -> None:
        c.model_policy.configure(allowed_models=[DEEPSEEK], default_model=DEEPSEEK)

    request = AsyncMock()
    monkeypatch.setattr(c, "_ensure_server", reconfigure_on_backend_start)
    monkeypatch.setattr(c, "_request", request)
    with pytest.raises(ValueError, match="not allowed"):
        await c.start("should not launch", tmp_path, "plan", 0, model=MUSE)
    request.assert_not_awaited()
    assert c._launching == 0


@pytest.mark.asyncio
async def test_project_specific_agent_model_overrides_global_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Project-local OpenCode agents must not be masked by global config."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH",
        str(tmp_path / "server" / "runs.sqlite3"),
    )
    from subcontractor import server  # noqa: PLC0415

    project = tmp_path / "project"
    (project / ".opencode" / "agent").mkdir(parents=True)
    (project / ".opencode" / "agent" / "custom.md").write_text(
        f"---\nmode: all\nmodel: {MUSE}\n---\nReview safely.\n"
    )
    controller = OpenCodeController(
        "opencode", DEEPSEEK, allowed_models=[DEEPSEEK, MUSE]
    )
    monkeypatch.setattr(server, "controller", controller)
    seen: list[dict[str, Any] | None] = []

    async def api(
        method: str,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> Response:
        assert method == "GET"
        assert path == "/api/agent"
        seen.append(kwargs.get("params"))
        return Response(
            {
                "data": [
                    {
                        "id": "custom",
                        "mode": "all",
                        "model": {
                            "providerID": "opencode-go",
                            "id": "muse-spark-1.3-contributor",
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr(controller, "_request", api)
    result = await server._effective_model_for_agent("custom", None, project)
    assert result == MUSE
    assert seen == [{"location[directory]": str(project)}]
    assert (
        server._decorate_agent(
            {"name": "custom", "mode": "all", "model": MUSE},
            set(),
            "api",
        )["launchable"]
        is True
    )


def test_managed_profile_symlinks_and_manifest_symlinks_are_rejected(
    tmp_path: Path,
) -> None:
    """Never follow pre-existing links that point outside the managed directory."""
    directory = tmp_path / "profiles"
    directory.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("user-owned content")
    link = directory / "mcp-trap.md"
    link.symlink_to(outside)
    store = ProfileStore(directory)
    with pytest.raises(FileExistsError):
        store.create("trap", "description", "instructions")
    assert outside.read_text() == "user-owned content"
    manifest_target = tmp_path / "config.json"
    manifest_target.write_text('{"schema_version": 1, "profiles": {}}')
    store.manifest.symlink_to(manifest_target)
    with pytest.raises(ValueError, match="unsafe managed"):
        store.list()
    assert manifest_target.read_text() == '{"schema_version": 1, "profiles": {}}'


@pytest.mark.asyncio
async def test_internal_primary_agents_are_not_advertised_as_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenCode's internal title/compaction/summary roles are not user agents."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "internal" / "runs.sqlite3")
    )
    from subcontractor import server  # noqa: PLC0415

    controller = OpenCodeController("opencode", DEEPSEEK)
    monkeypatch.setattr(server, "controller", controller)
    item = server._decorate_agent(
        {"name": "title", "mode": "primary", "model": DEEPSEEK},
        set(),
        "api",
    )
    assert item["internal"] is True
    assert item["launchable"] is False
    with pytest.raises(ValueError, match="not an entry point"):
        await server._effective_model_for_agent("title", None)


def test_host_ceiling_filters_discovered_profile_models_without_startup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disallowed global profile models should not crash a restricted instance."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "module" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    folder = tmp_path / "agents"
    folder.mkdir()
    (folder / "special.md").write_text(
        f"---\nmodel: {MUSE}\nmode: primary\n---\nReview only.\n"
    )
    (folder / "invalid.md").write_text(
        "---\nmodel: invalid-no-provider\nmode: primary\n---\nIgnored.\n"
    )
    monkeypatch.setattr(server, "OPENCODE_AGENT_DIRS", (folder,))
    monkeypatch.setattr(server, "OPENCODE_CONFIG", tmp_path / "no-config.json")
    monkeypatch.setattr(server, "OPENCODE_CONFIG_JSONC", tmp_path / "no-config.jsonc")
    monkeypatch.setattr(server, "PINNED_MODEL", DEEPSEEK)
    monkeypatch.setenv("OPENCODE_SUBAGENTS_MODEL_CEILING", DEEPSEEK)
    monkeypatch.delenv("OPENCODE_SUBAGENTS_ALLOWED_MODELS", raising=False)
    assert server._initial_models() == [DEEPSEEK]
    policy = ModelPolicy(
        None,
        DEEPSEEK,
        server._initial_models(),
        server._host_model_ceiling(),
    )
    assert policy.select(None) == DEEPSEEK
    with pytest.raises(ValueError, match="not allowed"):
        policy.select(MUSE)


def test_profile_revision_rejects_float_without_manifest_corruption(
    tmp_path: Path,
) -> None:
    """Malformed JSON numeric revisions cannot poison the reusable manifest."""
    store = ProfileStore(tmp_path / "profiles")
    store.create("review", "a reviewer", "Read and report evidence")
    with pytest.raises(ValueError, match="positive integer"):
        store.update("review", expected_revision=1.0, description="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive integer"):
        store.delete("review", expected_revision=True, confirm=True)  # type: ignore[arg-type]
    assert store.get("review")["revision"] == 1
    assert store.list()[0]["healthy"] is True


def test_initial_model_alternative_is_muse_and_can_be_reordered(tmp_path: Path) -> None:
    """Preferred Go alias and the first Muse fallback survive persistence."""
    preferred = "opencode-go/deepseek-v4.1-flash"
    store = RunStore(tmp_path / "db" / "runs.sqlite3")
    policy = ModelPolicy(store, preferred, [preferred, MUSE])
    assert policy.default == preferred
    assert policy.as_dict()["fallback_models"] == [MUSE]
    next_policy = policy.configure(fallback_models=[MUSE], expected_revision=0)
    assert next_policy["fallback_models"] == [MUSE]
    restored = ModelPolicy(store, preferred, [preferred])
    assert restored.default == preferred
    assert restored.as_dict()["fallback_models"] == [MUSE]
    # Choosing the former fallback swaps the recommendation intelligently.
    swapped = restored.configure(default_model=MUSE)
    assert swapped["default_model"] == MUSE
    assert swapped["fallback_models"] == [preferred]
    with pytest.raises(ValueError, match="fallback_models"):
        restored.configure(fallback_models=[MUSE])


@pytest.mark.asyncio
async def test_model_switch_fences_concurrent_new_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No prompt can dispatch before the in-flight model switch completes."""
    controller = OpenCodeController(
        "opencode", DEEPSEEK, allowed_models=[DEEPSEEK, MUSE]
    )
    run = RunState(
        "run_switch_fence",
        "ses_switch_fence",
        tmp_path,
        "plan",
        model=DEEPSEEK,
    )
    controller._runs[run.run_id] = run
    started = asyncio.Event()
    release = asyncio.Event()

    async def backend(method: str, path: str, **kwargs: Any) -> Response:  # noqa: ANN401
        del kwargs
        assert method == "POST"
        assert path == "/api/session/ses_switch_fence/model"
        started.set()
        await release.wait()
        return Response({"data": {}})

    monkeypatch.setattr(controller, "_request", backend)
    prompt = AsyncMock()
    monkeypatch.setattr(controller, "_post_prompt", prompt)
    task = asyncio.create_task(controller.switch_run_model(run.run_id, MUSE))
    await asyncio.wait_for(started.wait(), timeout=1)
    reply = await controller.message(run.run_id, "New turn", "queue")
    assert reply["ok"] is False
    assert "model switch in progress" in reply["error"]
    prompt.assert_not_awaited()
    release.set()
    assert (await asyncio.wait_for(task, timeout=2))["ok"] is True
    assert run.model_switching is False
    assert run.model == MUSE


def test_host_ceiling_tightened_after_saved_policy_does_not_stop_server(
    tmp_path: Path,
) -> None:
    """A saved model policy outside the new host ceiling is restricted, not run."""
    path = RunStore(tmp_path / "saved" / "runs.db")
    original = ModelPolicy(path, DEEPSEEK, [DEEPSEEK, MUSE])
    original.configure(default_model=MUSE)
    narrowed = ModelPolicy(path, DEEPSEEK, [DEEPSEEK], ceiling=[DEEPSEEK])
    assert narrowed.allowed == (DEEPSEEK,)
    assert narrowed.default == DEEPSEEK
    assert narrowed.as_dict()["fallback_models"] == []
    assert "restricted" in (narrowed.as_dict()["warning"] or "")
    with pytest.raises(ValueError, match="not allowed"):
        narrowed.select(MUSE)
    saved = path.get_setting("model_policy")
    assert saved is not None
    assert saved["default_model"] == MUSE
    repaired = narrowed.configure(
        allowed_models=[DEEPSEEK],
        default_model=DEEPSEEK,
        fallback_models=[],
        expected_revision=1,
    )
    assert repaired["warning"] is None
    persisted = path.get_setting("model_policy")
    assert persisted is not None
    assert persisted["default_model"] == DEEPSEEK


def test_initial_default_outside_allowed_selects_permitted_model() -> None:
    """An env misconfiguration remains safe and visible rather than breaking boot."""
    policy = ModelPolicy(None, DEEPSEEK, [MUSE], ceiling=[MUSE])
    assert policy.default == MUSE
    assert policy.as_dict()["warning"]
    assert policy.select(None) == MUSE
    with pytest.raises(ValueError, match="not allowed"):
        policy.select(DEEPSEEK)


def test_model_revision_must_be_integer() -> None:
    """JSON booleans and floats cannot bypass the policy revision guard."""
    policy = ModelPolicy(None, DEEPSEEK, [DEEPSEEK, MUSE])
    with pytest.raises(ValueError, match="non-negative integer"):
        policy.configure(expected_revision=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-negative integer"):
        policy.configure(expected_revision=0.0)  # type: ignore[arg-type]
    assert policy.revision == 0
    assert policy.as_dict()["fallback_models"] == [MUSE]


@pytest.mark.asyncio
async def test_live_registry_builtin_default_is_not_mislabelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not mistake OpenCode's resolved global model for an override."""
    monkeypatch.setenv(
        "OPENCODE_SUBAGENTS_STATE_PATH", str(tmp_path / "service" / "runs.db")
    )
    from subcontractor import server  # noqa: PLC0415

    controller = OpenCodeController(
        "opencode", DEEPSEEK, allowed_models=[DEEPSEEK, MUSE]
    )
    controller.model_policy.configure(default_model=MUSE)
    monkeypatch.setattr(server, "controller", controller)
    monkeypatch.setattr(server, "OPENCODE_CONFIG", tmp_path / "no.json")
    monkeypatch.setattr(server, "OPENCODE_CONFIG_JSONC", tmp_path / "no.jsonc")
    monkeypatch.setattr(server, "OPENCODE_AGENT_DIRS", (tmp_path / "empty",))
    displayed = server._decorate_agent(
        {"name": "plan", "mode": "primary", "model": DEEPSEEK},
        set(),
        "api",
    )
    assert displayed["configured_model"] is None
    assert displayed["effective_model"] == MUSE
