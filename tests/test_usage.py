# pyright: reportPrivateUsage=false
"""Token and cost accounting from OpenCode's session figures."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from subcontractor.controller import OpenCodeController, RunState
from subcontractor.state_store import RunStore
from subcontractor.usage import UsageLedger, cost_status, parse_session_usage, run_sums

AZURE = "azure-foundry/deepseek-v4.1-flash-1017"
GO = "opencode-go/subq-savant-1.4-free"


def _session(
    model: str,
    *,
    tokens: tuple[int, int, int, int, int],
    cost: float,
    created_s: float | None = None,
) -> dict[str, Any]:
    provider, _, name = model.partition("/")
    return {
        "id": "ses_x",
        "model": {"providerID": provider, "id": name, "variant": "max"},
        "cost": cost,
        "tokens": {
            "input": tokens[0],
            "output": tokens[1],
            "reasoning": tokens[2],
            "cache": {"read": tokens[3], "write": tokens[4]},
        },
        "time": {"created": int((created_s or time.time()) * 1000)},
    }


def test_session_figures_are_parsed_as_opencode_reports_them() -> None:
    """Shape recorded from OpenCode 2.6.4 for a finished free-model session."""
    parsed = parse_session_usage(
        {
            "id": "ses_d743a6d12ffe1HaFUqBVdqwhXC",
            "model": {
                "id": "deepseek-v4.1-flash-free",
                "providerID": "opencode",
                "variant": "default",
            },
            "cost": 0,
            "tokens": {
                "input": 7361,
                "output": 3,
                "reasoning": 0,
                "cache": {"read": 2688, "write": 0},
            },
            "time": {"created": 1_797_641_310_961},
        }
    )
    assert parsed is not None
    assert parsed.model == "opencode/deepseek-v4.1-flash-free"
    assert parsed.tokens == (7361, 3, 0, 2688, 0)
    assert parsed.cost == 0
    assert parsed.created_s == pytest.approx(1_797_641_310.961)


@pytest.mark.parametrize("session", [{}, {"tokens": "lots"}, {"tokens": None}])
def test_a_session_without_token_figures_reports_no_usage(
    session: dict[str, Any],
) -> None:
    """An older OpenCode is "unavailable", not "zero"."""
    assert parse_session_usage(session) is None


def test_malformed_amounts_count_as_zero() -> None:
    parsed = parse_session_usage(
        {"tokens": {"input": -5, "output": "x", "cache": []}, "cost": float("nan")}
    )
    assert parsed is not None
    assert parsed.tokens == (0, 0, 0, 0, 0)
    assert parsed.cost == 0


def test_cost_is_only_trusted_when_the_provider_reported_one() -> None:
    assert cost_status(0, 0, 0) == "none"
    assert cost_status(1000, 0, 0) == "unreported"
    assert cost_status(1000, 1000, 0.5) == "reported"
    assert cost_status(1000, 400, 0.2) == "partial"
    mixed = run_sums([((100, 10, 0, 0, 0), 0.5), ((200, 20, 0, 0, 0), 0.0)])
    assert mixed["cost"] == 0.5
    assert mixed["cost_status"] == "partial"
    free = run_sums([((100, 10, 0, 5000, 0), 0.0)])
    assert free["cost_status"] == "unreported"
    assert free["fresh"] == 110
    assert free["total"] == 5110


def test_ledger_reports_hour_day_rate_and_peak_per_model() -> None:
    ledger = UsageLedger(None)
    at = 1_800_000_000.0
    minute = at - at % 60
    # An hour and a half ago: counted for the day only.
    ledger.add(AZURE, minute - 90 * 60, (1000, 100, 0, 0, 0), 0.25)
    # Two minutes ago and the previous minute: the busy spell.
    ledger.add(AZURE, minute - 120, (60_000, 2000, 500, 300_000, 0), 0.5)
    ledger.add(AZURE, minute - 30, (30_000, 1000, 0, 100_000, 0), 0.25)
    ledger.add(GO, minute - 30, (5000, 100, 0, 0, 0), 0.0)
    ledger.add(GO, minute - 3 * 86_400, (999, 0, 0, 0, 0), 0.0)  # too old
    summary = ledger.summary(minute + 30)
    assert [item["model"] for item in summary["models"]] == [AZURE, GO]
    azure, go = summary["models"]
    assert azure["day"]["input"] == 91_000
    assert azure["day"]["cost"] == 1.0
    assert azure["hour"]["input"] == 90_000
    assert azure["hour"]["cost"] == 0.75
    assert azure["hour"]["cost_status"] == "reported"
    assert azure["peak_fresh"] == 62_500
    assert azure["peak_total"] == 362_500
    assert azure["series_fresh"][-2] == 31_000  # the previous minute
    assert azure["series_fresh"][-3] == 62_500
    # Previous minute plus the 30 s of this one, over 1.5 minutes.
    assert azure["rate_fresh"] == pytest.approx(31_000 / 1.5, abs=0.1)
    # Reported zero cost is "unreported", never free.
    assert go["day"]["cost_status"] == "unreported"
    assert go["day"]["cost"] == 0
    assert go["day"]["input"] == 5000


def test_ledger_survives_a_restart(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "state.sqlite3")
    at = time.time()
    first = UsageLedger(store)
    first.add(AZURE, at, (100, 10, 0, 1000, 0), 0.01)
    first.add(AZURE, at, (50, 5, 0, 0, 0), 0.0)
    second = UsageLedger(store)
    (azure,) = second.summary(at)["models"]
    assert azure["day"]["input"] == 150
    assert azure["day"]["cache_read"] == 1000
    assert azure["day"]["cost"] == pytest.approx(0.01)
    # Only part of the tokens came with a cost.
    assert azure["day"]["cost_status"] == "partial"


def _controller(tmp_path: Path) -> tuple[OpenCodeController, RunState]:
    controller = OpenCodeController(
        "opencode", AZURE, state_path=tmp_path / "state.sqlite3", allowed_models=[AZURE]
    )
    run = RunState("run_usage", "ses_root", Path(), "build", model=AZURE)
    controller._runs[run.run_id] = run
    return controller, run


def test_a_new_session_counts_from_zero_and_a_known_one_by_its_change(
    tmp_path: Path,
) -> None:
    controller, run = _controller(tmp_path)
    assert controller._observe_usage(
        run, "ses_root", _session(AZURE, tokens=(1000, 50, 10, 4000, 0), cost=0.02)
    )
    # Nothing changed: not reported as a change.
    assert not controller._observe_usage(
        run, "ses_root", _session(AZURE, tokens=(1000, 50, 10, 4000, 0), cost=0.02)
    )
    assert controller._observe_usage(
        run, "ses_root", _session(AZURE, tokens=(1500, 80, 10, 9000, 0), cost=0.03)
    )
    child = _session(GO, tokens=(200, 20, 0, 0, 0), cost=0.0)
    assert controller._observe_usage(run, "ses_child", child)
    observed = controller.observe()
    usage = observed["runs"][0]["usage"]
    assert usage is not None
    assert usage["input"] == 1700
    assert usage["cache_read"] == 9000
    assert usage["cost"] == pytest.approx(0.03)
    # One of the two sessions reported no cost.
    assert usage["cost_status"] == "partial"
    models = {item["model"]: item for item in observed["usage"]["models"]}
    assert models[AZURE]["day"]["input"] == 1500
    assert models[AZURE]["day"]["cost"] == pytest.approx(0.03)
    assert models[GO]["day"]["output"] == 20
    assert models[GO]["day"]["cost_status"] == "unreported"


def test_an_old_session_first_seen_now_only_sets_a_baseline(tmp_path: Path) -> None:
    """A run from before usage was recorded must not spike the last minute."""
    controller, run = _controller(tmp_path)
    old = _session(
        AZURE,
        tokens=(2_000_000, 30_000, 50_000, 33_000_000, 0),
        cost=0.9,
        created_s=time.time() - 3600,
    )
    assert controller._observe_usage(run, "ses_root", old)
    assert controller.observe()["usage"]["models"] == []
    # The run's own total still shows what the session has used.
    usage = controller.observe()["runs"][0]["usage"]
    assert usage is not None
    assert usage["input"] == 2_000_000
    old["tokens"]["input"] += 4000
    assert controller._observe_usage(run, "ses_root", old)
    (azure,) = controller.observe()["usage"]["models"]
    assert azure["day"]["input"] == 4000


def test_usage_is_saved_with_the_run_and_the_ledger(tmp_path: Path) -> None:
    controller, run = _controller(tmp_path)
    controller._observe_usage(
        run, "ses_root", _session(AZURE, tokens=(1000, 50, 10, 4000, 0), cost=0.02)
    )
    controller._notify(run)
    restored = OpenCodeController(
        "opencode", AZURE, state_path=tmp_path / "state.sqlite3", allowed_models=[AZURE]
    )
    again = restored._runs["run_usage"]
    assert again.usage_sessions == run.usage_sessions
    (azure,) = restored.observe()["usage"]["models"]
    assert azure["day"]["input"] == 1000
    # No double count when the same reading arrives after the restart.
    assert not restored._observe_usage(
        again, "ses_root", _session(AZURE, tokens=(1000, 50, 10, 4000, 0), cost=0.02)
    )
    assert restored.observe()["usage"]["models"][0]["day"]["input"] == 1000


def test_a_run_without_token_figures_has_no_usage(tmp_path: Path) -> None:
    controller, run = _controller(tmp_path)
    assert not controller._observe_usage(run, "ses_root", {"id": "ses_root"})
    assert controller.observe()["runs"][0]["usage"] is None
