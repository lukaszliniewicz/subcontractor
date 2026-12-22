"""What is left of the OpenCode Go quota, and what that means for a model.

OpenCode reads the figures from its Console, for the account its server is
signed in to. They cover OpenCode Go only: other providers do not report
theirs through OpenCode, and Go's free models have a limit of their own.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

GO_PROVIDER = "opencode-go"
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


def quota_report(
    model: str,
    quota: tuple[QuotaWindow, ...] | QuotaUnavailableError,
    *,
    free_models: frozenset[str] | None,
    fallbacks: tuple[str, ...],
) -> dict[str, Any]:
    """Say whether ``model`` can be used now, as far as the quota goes.

    ``free_models`` is ``None`` when it is not known which are free.
    """

    def draws_on_go(item: str) -> bool | None:
        name = item.partition("#")[0]
        if name.partition("/")[0] != GO_PROVIDER:
            return False
        return None if free_models is None else name not in free_models

    report: dict[str, Any] = {"model": model}
    if isinstance(quota, QuotaUnavailableError):
        report["go_quota"] = None
        report["go_quota_unavailable"] = str(quota)
    else:
        now = time.time()
        report["go_quota"] = {item.name: item.describe(now) for item in quota}
    drawing = draws_on_go(model)
    if drawing is False:
        free = model.partition("/")[0] == GO_PROVIDER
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
        report["alternatives"] = [
            item for item in fallbacks if draws_on_go(item) is False
        ]
        report["note"] = (
            "a run on this model switches to the first alternative by itself, unless "
            "it is given fallback_models of its own"
            if report["alternatives"]
            else "no configured fallback model is unaffected, so a run on this model "
            "would fail"
        )
    else:
        report["status"] = "available"
    return report
