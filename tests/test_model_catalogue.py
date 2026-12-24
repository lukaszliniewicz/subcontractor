# pyright: reportPrivateUsage=false
"""Catalogue access mode, incremental allowlist edits and model search."""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import TYPE_CHECKING, Any

import pytest

from subcontractor.controller import OpenCodeController, _free_models
from subcontractor.model_policy import ModelPolicy
from subcontractor.state_store import RunStore

if TYPE_CHECKING:
    from pathlib import Path

DEEPSEEK = "opencode-go/deepseek-v4.1-flash"
MUSE = "opencode-go/muse-spark-1.3-contributor"
KIMI = "opencode-go/kimi-k3"
SONNET = "anthropic/claude-sonnet-5-5"
CATALOGUE: dict[str, frozenset[str]] = {
    DEEPSEEK: frozenset({"low", "high", "max"}),
    MUSE: frozenset[str](),
    KIMI: frozenset({"high"}),
    SONNET: frozenset[str](),
}


class Response:
    """Minimal native API response."""

    def __init__(self, data: object) -> None:
        """Keep decoded JSON."""
        self.data = data

    def json(self) -> object:
        """Return the decoded envelope."""
        return self.data


def _record(model: str, name: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    provider, _, identifier = model.partition("/")
    return {
        "id": identifier,
        "providerID": provider,
        "name": name,
        "status": "active",
        "enabled": True,
        # Native records carry connection details that must never leak.
        "settings": {"apiKey": "secret-key", "baseURL": "http://127.0.0.1:1/v1"},
        "headers": {"x-org": "org-secret"},
        "capabilities": {"tools": True, "input": ["text"]},
        "limit": {"context": 1_000_000, "output": 128_000},
        "cost": [{"input": 0.15, "output": 0.6}],
        "time": {"released": 1_792_195_200_000},
        **extra,
    }


NATIVE_MODELS = [
    _record(
        DEEPSEEK,
        "DeepSeek V4.1 Flash 1017",
        family="deepseek-flash",
        variants=[{"id": "low"}, {"id": "high"}, {"id": "max"}],
    ),
    _record(MUSE, "Muse Spark 1.3"),
    _record(KIMI, "Kimi K3", variants=[{"id": "high"}]),
    _record("opencode-go/kimi-k3.1-pro", "Kimi K3.1 Pro"),
    _record(SONNET, "Claude Sonnet 5.5"),
    _record("opencode/disabled-model", "Disabled", enabled=False),
]


def _controller(
    monkeypatch: pytest.MonkeyPatch,
    **kwargs: Any,  # noqa: ANN401
) -> tuple[OpenCodeController, list[str]]:
    controller = OpenCodeController(
        "opencode",
        DEEPSEEK,
        allowed_models=[DEEPSEEK, MUSE],
        model_access="catalogue",
        **kwargs,
    )
    calls: list[str] = []

    async def request(method: str, path: str, **_: Any) -> Response:  # noqa: ANN401
        calls.append(f"{method} {path}")
        assert (method, path) == ("GET", "/api/model")
        return Response({"data": NATIVE_MODELS})

    monkeypatch.setattr(controller, "_request", request)
    return controller, calls


def test_catalogue_mode_permits_reported_models_and_known_variants() -> None:
    """Catalogue models launch; unknown IDs, variants and ceiling breaches do not."""
    policy = ModelPolicy(None, DEEPSEEK, [DEEPSEEK, MUSE], model_access="catalogue")
    assert policy.select(None) == DEEPSEEK
    assert policy.select(KIMI, catalogue=CATALOGUE) == KIMI
    assert policy.select(f"{KIMI}#high", catalogue=CATALOGUE) == f"{KIMI}#high"
    with pytest.raises(ValueError, match="variant is unknown"):
        policy.select(f"{KIMI}#max", catalogue=CATALOGUE)
    with pytest.raises(ValueError, match="not reported"):
        policy.select("vendor/missing", catalogue=CATALOGUE)
    with pytest.raises(ValueError, match="unavailable"):
        policy.select(KIMI)
    ceiling = ModelPolicy(
        None,
        DEEPSEEK,
        [DEEPSEEK],
        [DEEPSEEK, KIMI],
        model_access="catalogue",
    )
    assert ceiling.select(KIMI, catalogue=CATALOGUE) == KIMI
    # Approving a base model in the ceiling approves its advertised variants.
    assert ceiling.select(f"{KIMI}#high", catalogue=CATALOGUE) == f"{KIMI}#high"
    with pytest.raises(ValueError, match="ceiling"):
        ceiling.select(SONNET, catalogue=CATALOGUE)
    # The same holds for a variant that is saved as the default.
    ceiling.configure(add_models=[f"{KIMI}#high"], default_model=f"{KIMI}#high")
    assert ceiling.select(None) == f"{KIMI}#high"
    with pytest.raises(ValueError, match="ceiling"):
        ceiling.configure(add_models=[f"{SONNET}#high"])
    strict = ModelPolicy(None, DEEPSEEK, [DEEPSEEK, MUSE])
    with pytest.raises(ValueError, match="not allowed"):
        strict.select(KIMI, catalogue=CATALOGUE)


def test_allowlisted_base_model_approves_its_advertised_variants() -> None:
    """In allowlist mode a listed base model covers the variants OpenCode reports."""
    policy = ModelPolicy(None, DEEPSEEK, [DEEPSEEK, MUSE])
    assert policy.needs_catalogue(f"{DEEPSEEK}#max")
    assert not policy.needs_catalogue(DEEPSEEK)
    assert not policy.needs_catalogue(f"{KIMI}#high")
    assert policy.select(f"{DEEPSEEK}#max", catalogue=CATALOGUE) == f"{DEEPSEEK}#max"
    with pytest.raises(ValueError, match="not advertised"):
        policy.select(f"{DEEPSEEK}#turbo", catalogue=CATALOGUE)
    with pytest.raises(ValueError, match="unavailable"):
        policy.select(f"{DEEPSEEK}#max")
    # The base model's listing does not open up unlisted base models.
    with pytest.raises(ValueError, match="not allowed"):
        policy.select(f"{KIMI}#high", catalogue=CATALOGUE)
    # A variant listed on its own still needs no catalogue.
    listed = ModelPolicy(None, DEEPSEEK, [DEEPSEEK, f"{KIMI}#high"])
    assert listed.select(f"{KIMI}#high") == f"{KIMI}#high"


def test_access_mode_and_incremental_edits_persist(tmp_path: Path) -> None:
    """add/remove edit the curated list; the access mode survives restarts."""
    db = RunStore(tmp_path / "private" / "runs.sqlite3")
    policy = ModelPolicy(db, DEEPSEEK, [DEEPSEEK, MUSE], model_access="catalogue")
    changed = policy.configure(add_models=[KIMI], expected_revision=0)
    assert changed["allowed_models"] == sorted([DEEPSEEK, MUSE, KIMI])
    assert changed["model_access"] == "catalogue"
    changed = policy.configure(remove_models=[MUSE], model_access="allowlist")
    assert MUSE not in changed["allowed_models"]
    # A removed fallback is dropped instead of invalidating the policy.
    assert changed["fallback_models"] == []
    with pytest.raises(ValueError, match="belong"):
        policy.configure(remove_models=[DEEPSEEK])
    with pytest.raises(ValueError, match="model_access"):
        policy.configure(model_access="anything")
    saved = db.get_setting("model_policy")
    assert saved is not None
    # Allowlist policies keep the v1 shape so older releases can roll back.
    assert saved["schema_version"] == 1
    assert "model_access" not in saved
    reloaded = ModelPolicy(db, DEEPSEEK, [DEEPSEEK], model_access="catalogue")
    assert reloaded.model_access == "allowlist"
    assert reloaded.allowed == (DEEPSEEK, KIMI)
    assert reloaded.default == DEEPSEEK


def test_schema_v1_policy_is_not_widened_on_upgrade(tmp_path: Path) -> None:
    """A curated pre-catalogue policy stays allowlist-only until opted in."""
    db = RunStore(tmp_path / "private" / "runs.sqlite3")
    db.set_setting(
        "model_policy",
        {
            "schema_version": 1,
            "revision": 3,
            "default_model": DEEPSEEK,
            "allowed_models": [DEEPSEEK, MUSE],
            "fallback_models": [MUSE],
        },
    )
    policy = ModelPolicy(db, DEEPSEEK, [DEEPSEEK], model_access="catalogue")
    assert policy.model_access == "allowlist"
    assert policy.warning is not None
    assert "catalogue" in policy.warning
    assert policy.revision == 3
    assert policy.allowed == (DEEPSEEK, MUSE)
    with pytest.raises(ValueError, match="not allowed"):
        policy.select(KIMI, catalogue=CATALOGUE)
    policy.configure(model_access="catalogue", expected_revision=3)
    saved = db.get_setting("model_policy")
    assert saved is not None
    assert saved["schema_version"] == 2
    reopened = ModelPolicy(db, DEEPSEEK, [DEEPSEEK])
    assert reopened.model_access == "catalogue"
    assert reopened.warning is None
    assert reopened.select(KIMI, catalogue=CATALOGUE) == KIMI


@pytest.mark.asyncio
async def test_select_model_consults_catalogue_only_when_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allowlisted launches never query OpenCode; others use a cached catalogue."""
    controller, calls = _controller(monkeypatch)
    assert await controller.select_model(None) == DEEPSEEK
    assert await controller.select_model(MUSE) == MUSE
    assert calls == []
    assert await controller.select_model(KIMI) == KIMI
    assert await controller.select_model(f"{DEEPSEEK}#high") == f"{DEEPSEEK}#high"
    assert calls == ["GET /api/model"]
    with pytest.raises(ValueError, match="not reported"):
        await controller.select_model("opencode/disabled-model")


@pytest.mark.asyncio
async def test_find_models_ranks_words_and_hides_connection_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Natural queries find exact IDs without leaking provider settings."""
    controller, _ = _controller(monkeypatch)
    found = await controller.find_models("kimi k3")
    assert [item["model"] for item in found["models"]] == [
        KIMI,
        "opencode-go/kimi-k3.1-pro",
    ]
    top = found["models"][0]
    assert top["allowed"] is True
    assert top["allowlisted"] is False
    assert top["variants"] == ["high"]
    assert top["cost_per_mtok"] == {"input": 0.15, "output": 0.6}
    assert top["context_tokens"] == 1_000_000
    assert top["released"] == "2026-10-17"
    sonnet = await controller.find_models("Sonnet 5.5")
    assert sonnet["models"][0]["model"] == SONNET
    by_name = await controller.find_models("flash 1017")
    assert by_name["models"][0]["model"] == DEEPSEEK
    scoped = await controller.find_models("kimi", provider="anthropic")
    assert scoped["match_count"] == 0
    missing = await controller.find_models("kimmi-k3")
    assert missing["match_count"] == 0
    assert KIMI in missing["did_you_mean"]
    dumped = json.dumps(await controller.available_models(detail=True))
    for secret in ("secret-key", "org-secret", "baseURL", "headers", "settings"):
        assert secret not in dumped


def _warming_controller(
    monkeypatch: pytest.MonkeyPatch,
    snapshots: list[list[dict[str, Any]]],
    *,
    real_sleep: bool = False,
    **kwargs: Any,  # noqa: ANN401
) -> tuple[OpenCodeController, list[str]]:
    """Serve each catalogue snapshot in turn, then keep serving the last one."""
    controller = OpenCodeController(
        "opencode",
        DEEPSEEK,
        allowed_models=[DEEPSEEK, MUSE, SONNET],
        **kwargs,
    )
    calls: list[str] = []

    async def request(method: str, path: str, **_: Any) -> Response:  # noqa: ANN401
        calls.append(f"{method} {path}")
        return Response({"data": snapshots[min(len(calls), len(snapshots)) - 1]})

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(controller, "_request", request)
    if not real_sleep:
        monkeypatch.setattr("subcontractor.controller.asyncio.sleep", no_sleep)
    return controller, calls


@pytest.mark.asyncio
async def test_find_models_waits_for_a_loading_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A starting OpenCode lists providers one by one; search waits for all."""
    anthropic_only = [
        item for item in NATIVE_MODELS if item["providerID"] == "anthropic"
    ]
    controller, calls = _warming_controller(
        monkeypatch, [[], anthropic_only, NATIVE_MODELS]
    )
    found = await controller.find_models("flash", provider="opencode-go")
    assert [item["model"] for item in found["models"]] == [DEEPSEEK]
    assert "catalogue_incomplete" not in found
    assert len(calls) == 3
    # The settled catalogue is cached for permission checks.
    await controller.model_catalogue()
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_find_models_reports_a_catalogue_that_never_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider still missing at the deadline is reported and reused briefly."""
    anthropic_only = [
        item for item in NATIVE_MODELS if item["providerID"] == "anthropic"
    ]
    controller, calls = _warming_controller(
        monkeypatch, [anthropic_only], catalogue_settle_s=0.0
    )
    found = await controller.find_models("flash", provider="opencode-go")
    assert found["match_count"] == 0
    assert found["catalogue_incomplete"]["missing_providers"] == ["opencode-go"]
    assert len(calls) == 1
    await controller.model_catalogue()
    assert len(calls) == 1
    controller._catalogue_expires_at = 0.0
    await controller.model_catalogue()
    assert len(calls) == 2


ANTHROPIC_ONLY = [item for item in NATIVE_MODELS if item["providerID"] == "anthropic"]


@pytest.mark.asyncio
async def test_catalogue_settle_stops_at_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider that never loads ends the wait at the deadline, not later."""
    controller, calls = _warming_controller(
        monkeypatch, [ANTHROPIC_ONLY], real_sleep=True, catalogue_settle_s=0.05
    )
    started = time.monotonic()
    found = await controller.find_models("flash", provider="opencode-go")
    assert time.monotonic() - started < 1.0
    # One read, one poll interval past the deadline, one final read.
    assert len(calls) == 2
    assert found["catalogue_incomplete"]["missing_providers"] == ["opencode-go"]


@pytest.mark.asyncio
async def test_a_known_gap_is_not_waited_for_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a timed-out settle, searches read once instead of waiting again."""
    controller, calls = _warming_controller(
        monkeypatch, [ANTHROPIC_ONLY], real_sleep=True, catalogue_settle_s=0.05
    )
    await controller.find_models("flash")
    first = len(calls)
    assert first == 2
    await controller.find_models("sonnet")
    assert len(calls) == first + 1
    listed = await controller.available_models()
    assert listed
    assert len(calls) == first + 2


@pytest.mark.asyncio
async def test_concurrent_refreshes_are_serialised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simultaneous searches share one settle instead of racing their own."""
    controller, calls = _warming_controller(
        monkeypatch, [[], ANTHROPIC_ONLY, NATIVE_MODELS]
    )
    first, second = await asyncio.gather(
        controller.find_models("flash", provider="opencode-go"),
        controller.find_models("kimi"),
    )
    assert first["models"][0]["model"] == DEEPSEEK
    assert second["models"][0]["model"] == KIMI
    assert "catalogue_incomplete" not in first
    assert "catalogue_incomplete" not in second
    assert len(calls) == 4


def test_catalogue_settle_must_be_finite() -> None:
    """A non-finite settle window would poll forever."""
    with pytest.raises(ValueError, match="catalogue_settle_s"):
        OpenCodeController("opencode", DEEPSEEK, catalogue_settle_s=math.inf)


@pytest.mark.asyncio
async def test_a_model_may_still_be_loading_just_after_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenCode answers before its lists are complete, which is not a refusal."""
    late = [*NATIVE_MODELS, {**NATIVE_MODELS[0], "providerID": "late", "id": "model"}]
    controller, calls = _warming_controller(
        monkeypatch, [NATIVE_MODELS, NATIVE_MODELS, late], model_access="catalogue"
    )
    # It loads them when first asked, however long it has been running.
    controller._backend_started_at = time.time() - 60
    controller._loading_until = {"/api/model": math.inf}
    assert await controller.select_model("late/model") == "late/model"
    assert len(calls) == 3
    assert 0 < controller._loading_until["/api/model"] - time.monotonic() <= 15
    # Later, a model that is not there does not exist.
    controller._loading_until = {"/api/model": time.monotonic()}
    with pytest.raises(ValueError, match="not reported"):
        await controller.select_model("late/other")


@pytest.mark.asyncio
async def test_a_list_that_stopped_growing_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Someone without the preset's plan need not wait the whole time for it."""
    monkeypatch.setattr("subcontractor.controller._CATALOGUE_STEADY_S", 0.3)
    controller, _calls = _warming_controller(
        monkeypatch, [[], [], NATIVE_MODELS], real_sleep=True, catalogue_settle_s=0
    )
    controller._loading_until = {"/api/model": math.inf}
    began = time.monotonic()
    catalogue = await controller.catalogue_with("late/model")
    assert DEEPSEEK in catalogue
    assert 0.3 <= time.monotonic() - began < 8


@pytest.mark.asyncio
async def test_a_slow_codex_does_not_use_up_the_time_for_opencode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenCode's list is complete before Codex is asked, and only once."""
    late = [*NATIVE_MODELS, {**NATIVE_MODELS[0], "providerID": "late", "id": "model"}]
    monkeypatch.setattr("subcontractor.controller._CATALOGUE_STEADY_S", 0.4)
    # Codex's models must not make OpenCode's empty list look complete.
    controller, calls = _warming_controller(
        monkeypatch, [[], [], [], NATIVE_MODELS, late], real_sleep=True
    )
    controller.catalogue_settle_s = 0
    controller.codex_enabled = True
    controller._loading_until = {"/api/model": math.inf}
    asked: list[int] = []

    async def models() -> list[dict[str, Any]]:
        asked.append(len(calls))
        await asyncio.sleep(0.6)
        return [{**NATIVE_MODELS[0], "providerID": "codex", "id": "gpt"}]

    monkeypatch.setattr(controller._codex, "models", models)
    catalogue = await controller.catalogue_with("late/model")
    assert asked == [5]
    assert {DEEPSEEK, "late/model", "codex/gpt"} <= set(catalogue)
    # Codex's own are not waited for by asking OpenCode.
    assert "codex/gpt" in await controller.catalogue_with("codex/gpt")
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_mcp_servers_may_still_be_connecting_just_after_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same holds for the servers a profile names."""

    def listed(state: str) -> list[dict[str, Any]]:
        return [{"name": "tracker", "status": {"status": state}}]

    controller, calls = _warming_controller(
        monkeypatch, [[], listed("connecting"), listed("connected")]
    )
    controller._loading_until = {"/api/mcp": math.inf}
    assert await controller.mcp_servers(["tracker"]) == {"tracker": "connected"}
    assert len(calls) == 3


def _priced(model: str, price: float) -> dict[str, Any]:
    return {"_model": model, "cost": [{"input": price, "output": price}]}


def test_zero_prices_mean_free_only_where_prices_are_given() -> None:
    """A subscription also reports zeros; OpenCode's own service does not."""
    records = [
        _priced("plan/a", 0),
        _priced("shop/a", 0),
        _priced("shop/b", 2),
        # All there is to see without an account.
        _priced("opencode/a-free", 0),
    ]
    assert _free_models(records) == {"shop/a", "opencode/a-free"}
    assert _free_models([*records, _priced("opencode/b", 1)]) == {
        "shop/a",
        "opencode/a-free",
    }
