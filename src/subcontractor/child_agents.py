"""Child agents a run spawns, and the rules that let it spawn them.

OpenCode runs a subagent (its ``task`` tool, permission action ``subagent``)
in a child session of the session that called it. The controller already
discovers those sessions; this module reduces each child's ``Session.Info``
record to a small summary worth keeping and showing, and turns a run's
subagent setting into the session permission rules OpenCode enforces.

Session rules are evaluated after the agent's own rules, last match winning,
so ``none`` overrides an agent that may spawn subagents and ``all`` overrides
one that may not. A child session is governed by its own agent's rules: a
list of allowed names limits what the run itself may start, not what a
general-purpose child may start in turn.
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal, TypedDict, cast

type SubagentMode = Literal["inherit", "none", "ask", "all"]
type SubagentSetting = SubagentMode | tuple[str, ...]

SUBAGENT_MODES: tuple[SubagentMode, ...] = ("inherit", "none", "ask", "all")
# A read-only profile may start only OpenCode's read-only explore agent: a
# general-purpose child can edit files whatever its parent's rules say.
READ_ONLY_SUBAGENTS: tuple[str, ...] = ("explore",)
MAX_SUBAGENT_NAMES = 32
_SUBAGENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SUBAGENT_ACTION = "subagent"

MAX_CHILD_TITLE_CHARS = 160
_MAX_LABEL_CHARS = 120
_OUTCOMES = {"succeeded": "completed", "failed": "failed", "interrupted": "interrupted"}
CHILD_STATUSES = frozenset({"running", "completed", "failed", "interrupted", "idle"})


class ChildInfo(TypedDict):
    """What is kept about one child session between polls and restarts."""

    parent_id: str | None
    title: str
    agent: str | None
    model: str | None
    status: str  # running, completed, failed, interrupted or idle
    created_at: float | None  # Unix seconds
    updated_at: float | None


def normalise_subagents(value: object) -> SubagentSetting:
    """Validate a caller's subagent setting; raise ``ValueError`` if unusable.

    ``None`` and ``"inherit"`` keep the agent's own rules. A list, or a string
    of comma-separated names, names the only subagents the run may start; an
    empty list is the same as ``"none"``.
    """
    if value is None:
        return "inherit"
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in SUBAGENT_MODES:
            return mode
        if not mode:
            message = "subagents must be inherit, none, ask, all, or subagent names"
            raise ValueError(message)
        value = value.split(",")
    if isinstance(value, list | tuple):
        items: list[object] = list(cast("list[object] | tuple[object, ...]", value))
        if not all(isinstance(item, str) for item in items):
            message = "subagent names must be strings"
            raise ValueError(message)
        names = sorted({cast("str", item).strip() for item in items} - {""})
        if len(names) > MAX_SUBAGENT_NAMES:
            message = f"at most {MAX_SUBAGENT_NAMES} subagent names may be allowed"
            raise ValueError(message)
        invalid = [name for name in names if not _SUBAGENT_NAME.match(name)]
        if invalid:
            message = f"not a subagent name: {invalid[0][:64]!r}"
            raise ValueError(message)
        return tuple(names) if names else "none"
    message = "subagents must be a mode string or a list of subagent names"
    raise ValueError(message)


def subagent_rules(setting: SubagentSetting) -> list[dict[str, str]]:
    """Return the session permission rules for a setting; ``[]`` for inherit."""
    if setting == "inherit":
        return []
    if isinstance(setting, tuple):
        return [
            {"action": _SUBAGENT_ACTION, "resource": "*", "effect": "deny"},
            *(
                {"action": _SUBAGENT_ACTION, "resource": name, "effect": "allow"}
                for name in setting
            ),
        ]
    effect = {"none": "deny", "ask": "ask", "all": "allow"}[setting]
    return [{"action": _SUBAGENT_ACTION, "resource": "*", "effect": effect}]


def subagents_payload(setting: SubagentSetting) -> str | list[str]:
    """The JSON form of a setting: a mode string or a list of names."""
    return list(setting) if isinstance(setting, tuple) else setting


def saved_subagents(raw: object) -> SubagentSetting:
    """Read a stored setting, falling back to ``inherit`` if malformed."""
    try:
        return normalise_subagents(raw)
    except ValueError:
        return "inherit"


def _label(value: object, limit: int = _MAX_LABEL_CHARS) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit]


def _seconds(value: object) -> float | None:
    """OpenCode times are milliseconds since the epoch."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return round(value / 1000, 3)


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _model_name(raw: object) -> str | None:
    if isinstance(raw, str):
        return _label(raw)
    if not isinstance(raw, dict):
        return None
    model = cast("dict[str, Any]", raw)
    provider, model_id = model.get("providerID"), model.get("id")
    if not isinstance(provider, str) or not isinstance(model_id, str):
        return None
    variant = model.get("variant")
    name = f"{provider}/{model_id}"
    if isinstance(variant, str) and variant:
        name = f"{name}#{variant}"
    return name[:_MAX_LABEL_CHARS]


def child_status(session: dict[str, Any]) -> str:
    """Whether a child is working now, or how its last turn ended."""
    raw_time = session.get("time")
    times = cast("dict[str, Any]", raw_time) if isinstance(raw_time, dict) else {}
    busy, idle = _seconds(times.get("busy")), _seconds(times.get("idle"))
    if busy is not None and (idle is None or idle < busy):
        return "running"
    outcome = session.get("outcome")
    if isinstance(outcome, str) and outcome in _OUTCOMES:
        return _OUTCOMES[outcome]
    return "idle"


def child_summary(session: dict[str, Any]) -> ChildInfo:
    """Reduce a child's ``Session.Info`` record to what is worth keeping."""
    raw_time = session.get("time")
    times = cast("dict[str, Any]", raw_time) if isinstance(raw_time, dict) else {}
    parent = session.get("parentID")
    return ChildInfo(
        parent_id=parent if isinstance(parent, str) and parent else None,
        title=_label(session.get("title"), MAX_CHILD_TITLE_CHARS) or "",
        agent=_label(session.get("agent")),
        model=_model_name(session.get("model")),
        status=child_status(session),
        created_at=_seconds(times.get("created")),
        updated_at=_seconds(times.get("updated")),
    )


def saved_child_info(raw: object, known: set[str]) -> dict[str, ChildInfo]:
    """Read stored summaries for known children, dropping malformed entries."""
    if not isinstance(raw, dict):
        return {}
    kept: dict[str, ChildInfo] = {}
    for key, value in cast("dict[object, object]", raw).items():
        if not isinstance(key, str) or key not in known or not isinstance(value, dict):
            continue
        item = cast("dict[str, Any]", value)
        status = item.get("status")
        created, updated = item.get("created_at"), item.get("updated_at")
        kept[key] = ChildInfo(
            parent_id=_label(item.get("parent_id")),
            title=_label(item.get("title"), MAX_CHILD_TITLE_CHARS) or "",
            agent=_label(item.get("agent")),
            model=_label(item.get("model")),
            status=status
            if isinstance(status, str) and status in CHILD_STATUSES
            else "idle",
            created_at=_finite(created),
            updated_at=_finite(updated),
        )
    return kept


def child_depths(root_id: str, info: dict[str, ChildInfo]) -> dict[str, int]:
    """Depth of each child below the root session (1 for direct children).

    A child whose parent is unknown counts as direct, so it is still shown.
    """
    depths: dict[str, int] = {}

    def depth(session_id: str, trail: frozenset[str]) -> int:
        if session_id in depths:
            return depths[session_id]
        parent = info[session_id]["parent_id"]
        if parent is None or parent == root_id or parent not in info or parent in trail:
            value = 1
        else:
            value = depth(parent, trail | {session_id}) + 1
        depths[session_id] = value
        return value

    for session_id in info:
        depth(session_id, frozenset())
    return depths
