"""What is left of a subscription's quota, and what that means for a model.

Two subscriptions report theirs. OpenCode reads the figures for OpenCode Go
from its Console, for the account its server is signed in to; Go's free models
have a limit of their own, which it does not report. Codex gives those of the
account it is signed in to. Other providers report none through OpenCode.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

GO_PROVIDER = "opencode-go"
# OpenCode's own service, whose free models need no account.
FREE_PROVIDER = "opencode"
CODEX_PROVIDER = "codex"
_HOUR_MINUTES = 60
_DAY_MINUTES = 24 * _HOUR_MINUTES
_FULL_PERCENT = 100
_NOT_SIGNED_IN = (
    "OpenCode is not signed in to an OpenCode account in this service's database; "
    "a Go API key alone does not give access to the figures"
)


class QuotaUnavailableError(Exception):
    """OpenCode could not say what is left; the message says why."""


@dataclass(frozen=True, slots=True)
class QuotaWindow:
    """One period the quota is counted over."""

    name: str
    used_percent: float
    limited: bool
    resets_at: float

    def describe(self, now: float) -> dict[str, Any]:
        """Summarise the window for a caller."""
        reset = datetime.fromtimestamp(self.resets_at, UTC)
        return {
            "used_percent": self.used_percent,
            "limited": self.limited,
            "resets_at": reset.isoformat(timespec="seconds"),
            "resets_in_min": max(0, math.ceil((self.resets_at - now) / 60)),
        }


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _reset_time(value: object, per_second: int) -> float | None:
    """Read a time that can be shown as a date, in seconds."""
    number = _number(value)
    if number is None:
        return None
    try:
        datetime.fromtimestamp(number / per_second, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return number / per_second


def read_go_quota(body: object) -> tuple[QuotaWindow, ...]:
    """Read the Go windows from OpenCode's usage-limits reply."""
    data = cast("dict[str, Any]", body).get("data") if isinstance(body, dict) else None
    if data is None:
        raise QuotaUnavailableError(_NOT_SIGNED_IN)
    raw = cast("dict[str, Any]", data).get("go") if isinstance(data, dict) else None
    if raw is None:
        message = "the signed-in OpenCode account has no OpenCode Go plan"
        raise QuotaUnavailableError(message)
    windows: list[QuotaWindow] = []
    for name, meter in (
        cast("dict[str, Any]", raw).items() if isinstance(raw, dict) else ()
    ):
        values = cast("dict[str, Any]", meter) if isinstance(meter, dict) else {}
        percent = _number(values.get("percent"))
        resets_at = _reset_time(values.get("resetsAt"), 1000)
        limited = values.get("limited")
        if percent is None or resets_at is None or not isinstance(limited, bool):
            windows.clear()
            break
        windows.append(QuotaWindow(name, percent, limited, resets_at))
    if not windows:
        message = "OpenCode returned the figures in an unknown form"
        raise QuotaUnavailableError(message)
    return tuple(windows)


def _span(minutes: float | None, position: str) -> str:
    """Name a window by its length, as Codex gives no names."""
    if not minutes:
        return position
    if minutes % _DAY_MINUTES == 0:
        days = int(minutes // _DAY_MINUTES)
        return "weekly" if days == 7 else f"{days} days"  # noqa: PLR2004
    return f"{minutes / _HOUR_MINUTES:g} hours"


def read_codex_quota(reply: dict[str, Any]) -> tuple[QuotaWindow, ...]:
    """Read the windows from Codex's rate-limit reply."""
    raw = reply.get("rateLimits")
    limits = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
    # Set once a limit is reached, whichever window it belongs to.
    reached = bool(limits.get("rateLimitReachedType")) or (
        reply.get("ordinaryUsageAllowed") is False
    )
    windows: list[QuotaWindow] = []
    for position in ("primary", "secondary"):
        values = limits.get(position)
        if not isinstance(values, dict):
            continue
        meter = cast("dict[str, Any]", values)
        percent = _number(meter.get("usedPercent"))
        resets_at = _reset_time(meter.get("resetsAt"), 1)
        if percent is None or resets_at is None:
            continue
        name = _span(_number(meter.get("windowDurationMins")), position)
        windows.append(QuotaWindow(name, percent, percent >= _FULL_PERCENT, resets_at))
    if not windows:
        message = "Codex reported no limits for this account"
        raise QuotaUnavailableError(message)
    if reached and not any(item.limited for item in windows):
        fullest = max(windows, key=lambda item: item.used_percent)
        windows = [replace(item, limited=item is fullest) for item in windows]
    return tuple(windows)


def _prospects(source: str, *, found: bool) -> str:
    """What becomes of a run on a model whose quota is used up."""
    if source == CODEX_PROVIDER:
        return (
            "a run on this model would fail, as runs in Codex cannot switch to "
            "OpenCode's models; start one with such a model instead"
        )
    if found:
        return (
            "a run on this model switches to the first alternative by itself, unless "
            "it is given fallback_models of its own"
        )
    return (
        "no configured fallback model is unaffected, so a run on this model would fail"
    )


def quota_report(
    model: str,
    quota: tuple[QuotaWindow, ...] | QuotaUnavailableError,
    *,
    free_models: frozenset[str] | None,
    fallbacks: tuple[str, ...],
) -> dict[str, Any]:
    """Say whether ``model`` can be used now, as far as the quota goes.

    ``quota`` is the one of the model's own subscription, or that of OpenCode
    Go when it has none. ``free_models`` is ``None`` when it is not known which
    are free.
    """
    provider = model.partition("/")[0]
    source = CODEX_PROVIDER if provider == CODEX_PROVIDER else GO_PROVIDER

    def draws_on_quota(item: str) -> bool | None:
        name = item.partition("#")[0]
        if name.partition("/")[0] != source:
            return False
        if source == CODEX_PROVIDER:
            return True
        return None if free_models is None else name not in free_models

    report: dict[str, Any] = {"model": model, "quota_of": source}
    if isinstance(quota, QuotaUnavailableError):
        report["quota"] = None
        report["quota_unavailable"] = str(quota)
    else:
        now = time.time()
        report["quota"] = {item.name: item.describe(now) for item in quota}
    drawing = draws_on_quota(model)
    if drawing is False:
        free = provider == GO_PROVIDER
        report["status"] = "not_reported"
        report["note"] = (
            "a free model does not draw on the Go quota; it has a limit of its own, "
            "which OpenCode does not report"
            if free
            else "OpenCode reports no quota for this provider"
        )
    elif isinstance(quota, QuotaUnavailableError):
        report["status"] = "unknown"
    elif drawing is None:
        report["status"] = "unknown"
        report["note"] = (
            "OpenCode's model list could not be read, so this may be a free model, "
            "which does not draw on the Go quota"
        )
    elif spent := [item for item in quota if item.limited]:
        report["status"] = "used_up"
        report["available_at"] = datetime.fromtimestamp(
            max(item.resets_at for item in spent), UTC
        ).isoformat(timespec="seconds")
        # A run cannot move between OpenCode and Codex.
        in_codex = source == CODEX_PROVIDER
        report["alternatives"] = [
            item
            for item in fallbacks
            if (item.partition("/")[0] == CODEX_PROVIDER) == in_codex
            and draws_on_quota(item) is False
        ]
        report["note"] = _prospects(source, found=bool(report["alternatives"]))
    else:
        report["status"] = "available"
    return report
