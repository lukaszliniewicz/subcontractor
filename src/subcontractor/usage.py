"""Token and cost accounting read from OpenCode's own session figures.

OpenCode keeps running totals on every session (``GET /api/session/{id}`` and
the child listing return ``tokens`` and ``cost``). The controller reads them on
each poll, keeps the latest figures per session on the run, and adds the change
since the previous reading to a per-model, per-minute ledger. The ledger is
what the dashboard charts: tokens per minute show when concurrent runs on one
deployment approach its rate limit.

What the figures mean:

* ``input`` is prompt tokens that were not served from the provider's cache,
  ``cache_read`` and ``cache_write`` are the cached parts, ``output`` is
  completion text and ``reasoning`` is thinking. A cache read is billed
  (if at all) at a fraction of an input token but may still count towards a
  provider's tokens-per-minute quota, so both totals are kept apart.
* ``cost`` is computed by OpenCode from the price table it holds for the
  model, not read from an invoice. OpenCode Go, free models and some
  self-hosted deployments report 0 whatever the usage. A zero cost next to
  real token counts therefore means "not reported" and is never shown as free.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict, cast

if TYPE_CHECKING:
    from subcontractor.state_store import RunStore

KINDS = ("input", "output", "reasoning", "cache_read", "cache_write")
# Ledger minutes kept; the dashboard shows the last hour and the last day.
HOUR_MINUTES = 60
DAY_MINUTES = 24 * 60
_RETAINED_MINUTES = 2 * DAY_MINUTES
_PRUNE_EVERY_S = 3600.0
_MAX_MODELS = 64
# Fields of a ledger bucket: the five token kinds, cost, and the tokens that
# came with a reported (non-zero) cost.
_COST = 5
_PRICED = 6
_FIELDS = 7
type Bucket = list[float]


class Sums(TypedDict):
    """Totals over some span of time or for one run."""

    input: int
    output: int
    reasoning: int
    cache_read: int
    cache_write: int
    # input + output + reasoning: work the model did on new text.
    fresh: int
    # Every kind, cached reads included.
    total: int
    cost: float
    # "reported": every token carried a cost. "partial": only some did.
    # "unreported": tokens were used but the provider reported no cost.
    # "none": nothing was used.
    cost_status: str


class ModelUsage(TypedDict):
    """One model's usage, from the ledger."""

    model: str
    hour: Sums
    day: Sums
    # Tokens per minute: the trailing minute or so, and the busiest minute of
    # the last hour, counting new text only (``fresh``) and with the cache.
    rate_fresh: float
    rate_total: float
    peak_fresh: int
    peak_total: int
    # Per-minute series for the last hour, oldest first.
    series_fresh: list[int]
    series_total: list[int]


class UsageObservation(TypedDict):
    """Usage for every model seen in the last day, busiest first."""

    models: list[ModelUsage]
    # Whether totals are complete: False while loading from disk failed.
    complete: bool


@dataclass(frozen=True, slots=True)
class SessionUsage:
    """One reading of a session's running totals."""

    model: str | None
    tokens: tuple[int, int, int, int, int]
    cost: float
    created_s: float | None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def parse_session_usage(session: dict[str, Any]) -> SessionUsage | None:
    """Read ``tokens``, ``cost`` and ``model`` from an OpenCode session object.

    Returns None when the session carries no token figures (an older OpenCode),
    so that the caller reports usage as unavailable instead of as zero.
    """
    raw_tokens = session.get("tokens")
    if not isinstance(raw_tokens, dict):
        return None
    tokens = cast("dict[str, Any]", raw_tokens)
    raw_cache = tokens.get("cache")
    cache = cast("dict[str, Any]", raw_cache) if isinstance(raw_cache, dict) else {}
    amounts = [
        _number(tokens.get("input")),
        _number(tokens.get("output")),
        _number(tokens.get("reasoning")),
        _number(cache.get("read")),
        _number(cache.get("write")),
    ]
    parsed = tuple(int(amount or 0) for amount in amounts)
    raw_model = session.get("model")
    model: str | None = None
    if isinstance(raw_model, dict):
        details = cast("dict[str, Any]", raw_model)
        provider, name = details.get("providerID"), details.get("id")
        if isinstance(provider, str) and isinstance(name, str) and provider and name:
            model = f"{provider}/{name}"
    raw_time = session.get("time")
    created = (
        _number(cast("dict[str, Any]", raw_time).get("created"))
        if isinstance(raw_time, dict)
        else None
    )
    return SessionUsage(
        model=model,
        tokens=cast("tuple[int, int, int, int, int]", parsed),
        cost=_number(session.get("cost")) or 0.0,
        created_s=created / 1000 if created is not None else None,
    )


def cost_status(tokens: int, priced_tokens: float, cost: float) -> str:
    """Say whether a cost can be trusted for the tokens it accompanies."""
    if tokens <= 0:
        return "none"
    if cost <= 0 or priced_tokens <= 0:
        return "unreported"
    return "reported" if priced_tokens >= tokens else "partial"


def _sums(bucket: Bucket) -> Sums:
    values = [int(bucket[index]) for index in range(5)]
    fresh = values[0] + values[1] + values[2]
    total = sum(values)
    cost = bucket[_COST]
    return Sums(
        input=values[0],
        output=values[1],
        reasoning=values[2],
        cache_read=values[3],
        cache_write=values[4],
        fresh=fresh,
        total=total,
        cost=round(cost, 6),
        cost_status=cost_status(total, bucket[_PRICED], cost),
    )


def run_sums(sessions: list[tuple[tuple[int, ...], float]]) -> Sums:
    """Add up session readings (tokens, cost) into one run's totals."""
    bucket: Bucket = [0.0] * _FIELDS
    for tokens, cost in sessions:
        spent = sum(tokens)
        for index, amount in enumerate(tokens):
            bucket[index] += amount
        bucket[_COST] += cost
        if cost > 0:
            bucket[_PRICED] += spent
    return _sums(bucket)


class UsageLedger:
    """Per-model token and cost totals by minute, kept in memory and on disk."""

    def __init__(self, store: RunStore | None) -> None:
        """Load the retained minutes from the store, if there is one."""
        self._store = store
        self._minutes: dict[str, dict[int, Bucket]] = {}
        self.complete = True
        self._last_prune = 0.0
        if store is not None:
            try:
                since = int(time.time() // 60) - _RETAINED_MINUTES
                for row in store.load_usage(since):
                    values = [float(value) for value in row[2:]]
                    self._bucket(str(row[0]), int(row[1]))[:] = [
                        *values[:5],
                        values[5],
                        values[6],
                    ]
            except Exception:  # noqa: BLE001 - usage must never stop the service
                self.complete = False

    def _bucket(self, model: str, minute: int) -> Bucket:
        per_model = self._minutes.get(model)
        if per_model is None:
            if len(self._minutes) >= _MAX_MODELS:
                model = "other"
            per_model = self._minutes.setdefault(model, {})
        return per_model.setdefault(minute, [0.0] * _FIELDS)

    def add(self, model: str, at: float, tokens: tuple[int, ...], cost: float) -> None:
        """Credit tokens and cost used just before ``at`` to ``model``."""
        spent = sum(tokens)
        if spent <= 0 and cost <= 0:
            return
        minute = int(at // 60)
        values = (*tokens, cost, spent if cost > 0 else 0)
        bucket = self._bucket(model, minute)
        for index, amount in enumerate(values):
            bucket[index] += amount
        if self._store is None:
            return
        try:
            self._store.add_usage(model, minute, tuple(float(v) for v in values))
            if at - self._last_prune > _PRUNE_EVERY_S:
                self._last_prune = at
                horizon = minute - _RETAINED_MINUTES
                self._store.prune_usage(horizon)
                for per_model in self._minutes.values():
                    for stale in [m for m in per_model if m < horizon]:
                        del per_model[stale]
        except Exception:  # noqa: BLE001 - usage must never stop the service
            self.complete = False

    def summary(self, at: float) -> UsageObservation:
        """Per-model totals for the last hour and day, and the current rate."""
        now_minute = int(at // 60)
        elapsed = at - now_minute * 60
        models: list[ModelUsage] = []
        for model, per_model in self._minutes.items():
            hour: Bucket = [0.0] * _FIELDS
            day: Bucket = [0.0] * _FIELDS
            fresh = [0] * HOUR_MINUTES
            total = [0] * HOUR_MINUTES
            for minute, bucket in per_model.items():
                age = now_minute - minute
                if age < 0 or age >= DAY_MINUTES:
                    continue
                for index, amount in enumerate(bucket):
                    day[index] += amount
                    if age < HOUR_MINUTES:
                        hour[index] += amount
                if age < HOUR_MINUTES:
                    slot = HOUR_MINUTES - 1 - age
                    amounts = [int(bucket[index]) for index in range(5)]
                    fresh[slot] = amounts[0] + amounts[1] + amounts[2]
                    total[slot] = sum(amounts)
            if not any(day[:5]) and day[_COST] <= 0:
                continue
            # The trailing minute: this minute so far plus the previous one,
            # spread over the time they cover.
            window_minutes = (60 + elapsed) / 60
            models.append(
                ModelUsage(
                    model=model,
                    hour=_sums(hour),
                    day=_sums(day),
                    rate_fresh=round((fresh[-1] + fresh[-2]) / window_minutes, 1),
                    rate_total=round((total[-1] + total[-2]) / window_minutes, 1),
                    peak_fresh=max(fresh),
                    peak_total=max(total),
                    series_fresh=fresh,
                    series_total=total,
                )
            )
        models.sort(key=lambda item: (-item["day"]["total"], item["model"]))
        return UsageObservation(models=models, complete=self.complete)
