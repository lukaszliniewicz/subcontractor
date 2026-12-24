"""Telling callers what is left of the OpenCode Go quota."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController

if TYPE_CHECKING:
    from pathlib import Path

PAID = "opencode-go/paid"
OTHER_PAID = "opencode-go/other-paid#max"
FREE = "opencode-go/gratis"
ELSEWHERE = "vendor/model"
PRICES = {PAID: 1.0, "opencode-go/other-paid": 2.0, FREE: 0.0, ELSEWHERE: 1.0}
HOUR = 3600.0


def _meter(percent: float, resets_in_s: float, *, limited: bool = False) -> Any:  # noqa: ANN401
    resets_ms = (time.time() + resets_in_s) * 1000
    return {"percent": percent, "limited": limited, "resetsAt": resets_ms}


def _limits(**changed: Any) -> dict[str, Any]:  # noqa: ANN401
    """OpenCode's reply, as version 2.6.6 gives it."""
    go = {
        "rolling": _meter(34, HOUR),
        "weekly": _meter(48, 50 * HOUR),
        "monthly": _meter(24, 300 * HOUR),
        **changed,
    }
    workspace = {"id": "wrk_secret", "name": "Secret", "usageURL": "https://secret"}
    return {"data": {"workspace": workspace, "go": go, "budgets": []}}


class OpenCode:
    """The two routes a quota check reads."""

    def __init__(self, limits: object, status: int = 200) -> None:
        """Answer the limits route with ``limits``, or raise it."""
        self.limits = limits
        self.status = status
        self.prices: dict[str, float] | None = PRICES
        self.reads = 0

    async def request(self, method: str, url: str, **_: Any) -> httpx.Response:  # noqa: ANN401
        """Answer one request."""
        request = httpx.Request(method, f"http://opencode{url}")
        if url == "/api/model":
            if self.prices is None:
                message = "no prices"
                raise httpx.ConnectError(message, request=request)
            models = [
                {
                    "providerID": name.partition("/")[0],
                    "id": name.partition("/")[2],
                    "enabled": True,
                    "variants": [{"id": "max"}],
                    "cost": [{"input": price, "output": price}],
                }
                for name, price in self.prices.items()
            ]
            return httpx.Response(200, json={"data": models}, request=request)
        assert url == "/api/experimental/usage/limits"
        self.reads += 1
        await asyncio.sleep(0)
        if isinstance(self.limits, Exception):
            raise self.limits
        reply = httpx.Response(self.status, json=self.limits, request=request)
        reply.raise_for_status()
        return reply


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:  # noqa: ANN401
    """Run the tool against a stand-in for OpenCode."""
    from subcontractor import server  # noqa: PLC0415

    async def run(
        opencode: OpenCode,
        model: str = "",
        fallbacks: tuple[str, ...] = (OTHER_PAID, FREE, ELSEWHERE),
        times: int = 1,
    ) -> dict[str, Any]:
        controller = OpenCodeController(
            "opencode",
            PAID,
            state_path=tmp_path / "state" / "runs.db",
            allowed_models=[PAID, *fallbacks],
            catalogue_settle_s=0,
        )
        controller.model_policy.fallbacks = fallbacks
        monkeypatch.setattr(controller, "_ensure_server", AsyncMock())
        monkeypatch.setattr(controller, "_request", opencode.request)
        monkeypatch.setattr(server, "controller", controller)
        replies = await asyncio.gather(
            *(server.check_quota(model) for _ in range(times))
        )
        return json.loads(replies[-1])

    return run


@pytest.mark.asyncio
async def test_the_default_model_has_quota_left(check: Any) -> None:  # noqa: ANN401
    reply = await check(OpenCode(_limits()))
    assert reply["ok"] is True
    assert (reply["model"], reply["status"]) == (PAID, "available")
    rolling = reply["quota"]["rolling"]
    assert (rolling["used_percent"], rolling["limited"]) == (34, False)
    assert rolling["resets_in_min"] == 60
    assert rolling["resets_at"].endswith("+00:00")
    assert list(reply["quota"]) == ["rolling", "weekly", "monthly"]
    # Whose account it is, is none of the callers' business.
    assert "secret" not in json.dumps(reply).lower()


@pytest.mark.asyncio
async def test_a_used_up_quota_names_what_still_works(check: Any) -> None:  # noqa: ANN401
    """It lasts until the last of the spent windows resets."""
    limits = _limits(
        rolling=_meter(100, HOUR, limited=True),
        monthly=_meter(100, 300 * HOUR, limited=True),
    )
    reply = await check(OpenCode(limits), OTHER_PAID)
    assert reply["status"] == "used_up"
    assert reply["available_at"] == reply["quota"]["monthly"]["resets_at"]
    assert reply["alternatives"] == [FREE, ELSEWHERE]
    assert "switches to the first alternative" in reply["note"]

    # Nor can a run move to Codex.
    reply = await check(OpenCode(limits), fallbacks=(OTHER_PAID, "codex/model"))
    assert reply["alternatives"] == []
    assert "would fail" in reply["note"]


@pytest.mark.parametrize("model", [FREE, f"{FREE}#max", ELSEWHERE])
@pytest.mark.asyncio
async def test_models_outside_the_quota_are_not_called_available(
    check: Any,  # noqa: ANN401
    model: str,
) -> None:
    """Nothing is known about their limits, and a spent Go quota is no matter."""
    limits = _limits(weekly=_meter(100, HOUR, limited=True))
    reply = await check(OpenCode(limits), model)
    assert reply["status"] == "not_reported"
    assert ("free model" in reply["note"]) is (model != ELSEWHERE)


@pytest.mark.parametrize(
    ("limits", "status", "reason"),
    [
        ({"data": None}, 200, "not signed in"),
        ({"data": {"workspace": {}, "budgets": []}}, 200, "no OpenCode Go plan"),
        ({"data": {"go": {"rolling": {"percent": "34"}}}}, 200, "unknown form"),
        ({"data": {"go": {}}}, 200, "unknown form"),
        (_limits(rolling=_meter(10**400, HOUR)), 200, "unknown form"),
        (_limits(rolling=_meter(34, 1e300)), 200, "unknown form"),
        ({}, 404, "does not report usage limits"),
        ({}, 503, "HTTP 503"),
        (httpx.ReadTimeout("slow"), 200, "ReadTimeout"),
    ],
)
@pytest.mark.asyncio
async def test_missing_figures_are_explained(
    check: Any,  # noqa: ANN401
    limits: object,
    status: int,
    reason: str,
) -> None:
    reply = await check(OpenCode(limits, status))
    assert (reply["ok"], reply["status"]) == (True, "unknown")
    assert reply["quota"] is None
    assert reason in reply["quota_unavailable"]


@pytest.mark.parametrize(
    ("model", "reason"),
    [
        ("opencode-go/payd", "not allowed"),
        (f"{PAID}#huge", "not advertised"),
        ("no-provider", "provider"),
        # On the allowlist, but its provider is not signed in.
        ("absent/model", "find_models"),
    ],
)
@pytest.mark.asyncio
async def test_a_model_no_run_could_use_is_not_called_available(
    check: Any,  # noqa: ANN401
    model: str,
    reason: str,
) -> None:
    reply = await check(OpenCode(_limits()), model, (ELSEWHERE, "absent/model"))
    assert reply["ok"] is False
    assert reason in reply["error"]


@pytest.mark.parametrize("spent", [True, False])
@pytest.mark.asyncio
async def test_without_prices_a_go_model_may_be_a_free_one(
    check: Any,  # noqa: ANN401
    *,
    spent: bool,
) -> None:
    """The figures are given all the same."""
    opencode = OpenCode(_limits(rolling=_meter(99, HOUR, limited=spent)))
    opencode.prices = None
    reply = await check(opencode, FREE)
    assert (reply["ok"], reply["status"]) == (True, "unknown")
    assert reply["quota"]["rolling"]["used_percent"] == 99
    assert "may be a free model" in reply["note"]
    assert (await check(opencode, ELSEWHERE))["status"] == "not_reported"


@pytest.mark.asyncio
async def test_the_figures_are_shared_but_failures_are_not_kept(
    check: Any,  # noqa: ANN401
) -> None:
    opencode = OpenCode(_limits())
    await check(opencode, times=5)
    assert opencode.reads == 1
    failing = OpenCode({}, 503)
    await check(failing, times=3)
    assert failing.reads == 3
