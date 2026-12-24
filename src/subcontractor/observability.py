"""Read-only observation shapes for local operator surfaces.

These ``TypedDict`` definitions deliberately avoid importing the controller so
that local dashboards can consume the snapshot contract without the runtime.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from typing import Any

    from subcontractor.usage import Sums, UsageObservation


class OpenCodeProcessObservation(TypedDict):
    """Liveness of the shared backend process without its credentials."""

    running: bool  # started and not yet exited
    pid: int | None
    base_url: str | None  # loopback URL while running; never credentials


class CapacityObservation(TypedDict):
    """Admission-slot occupancy relevant to launching another run."""

    occupied: int  # running, needs_permission, needs_input, cancel_unconfirmed runs
    launching: int  # admitted launches whose run record does not exist yet
    max: int  # concurrency limit in force
    configured_max: int  # the service's configured starting limit
    limit_ceiling: int  # the highest limit an operator may set


class ServiceObservation(TypedDict):
    """Service-wide state that is cheap to read on every observation tick."""

    observed_at: float  # Unix time of the snapshot
    state_generation: int
    closing: bool
    monitoring: bool  # autonomous liveness monitor is alive
    retention_task_running: bool  # periodic retention cleanup is alive
    retention_days: float
    prune_opencode: bool
    prune_dry_run: bool
    opencode: OpenCodeProcessObservation
    capacity: CapacityObservation
    model_policy: dict[str, Any]  # same shape as the list_models policy


class RunObservation(TypedDict):
    """Metadata and progress counters for one run, never its content."""

    run_id: str
    session_id: str
    title: str  # what the run is about; empty for runs saved without one
    agent: str
    model: str | None
    path: str  # working directory
    phase: str  # running, needs_permission, needs_input, completed, failed, ...
    created_at: float
    child_count: int
    child_running: int  # children busy at the last pass; 0 once the run stopped
    # Whether the run may start subagents: inherit (its agent's own rules),
    # none, ask, all, or the list of subagent names it may start.
    subagents: str | list[str]
    pending_permission_count: int
    pending_input_count: int  # questions or forms the agent is waiting on
    busy: bool  # a control operation is awaiting a backend response
    cancel_requested: bool
    model_switching: bool
    awaiting_fresh_idle: bool
    polling: bool  # a status poll is in flight
    pruning: bool
    managed_profile: bool
    profile_reserved: bool  # holds a live MCP profile-use reservation
    error: str | None  # free-text diagnostic; may name child or inbox IDs
    warning: str | None  # free-text diagnostic; may name child session IDs
    activity_cursor: int  # absolute cursor just past the newest activity entry
    last_activity_type: str | None
    last_activity_at: float | None  # Unix time of the newest activity entry
    output_chars: int  # total output produced, including evicted text
    retry_due_at: float | None  # Unix time of a pending automatic retry
    flags: list[str]  # problems the status does not show (empty_reply, ...)
    compactions: int  # completed compactions of the root session
    # Tokens and cost across the run's whole session tree, as OpenCode reports
    # them; None while no session has reported any. A cost of 0 next to tokens
    # carries ``cost_status`` "unreported", not "free".
    usage: Sums | None


class Observation(TypedDict):
    """One consistent read-only snapshot of the controller for operators."""

    service: ServiceObservation
    runs: list[RunObservation]  # newest created_at first, as in list_runs
    usage: UsageObservation  # per-model totals and rates from the usage ledger


class ChildObservation(TypedDict):
    """One child session a run's agents started, as last discovered."""

    session_id: str
    parent_id: str | None  # the run's root session or another child
    depth: int  # 1 for a child of the root session
    title: str  # OpenCode's title, usually the subagent's task description
    agent: str | None  # subagent profile, such as explore or general
    model: str | None
    # running, completed, failed, interrupted or idle. For a run that has
    # stopped, "running" means the child was last seen working.
    status: str
    created_at: float | None
    updated_at: float | None
    usage: Sums | None  # this child's own tokens and cost


class RunInspection(TypedDict):
    """One run's operator detail; includes content, so authenticated use only."""

    run: RunObservation
    permissions: list[dict[str, Any]]  # pending requests as OpenCode reported them
    # Pending forms (questions, MCP elicitation) in the controller's bounded
    # shape: id, session_id, kind, title, fields, and server/message if any.
    # After a restart an entry has no fields until the next poll.
    inputs: list[dict[str, Any]]
    child_sessions: list[str]
    children: list[ChildObservation]  # tree order: each parent before its children
    activity: list[dict[str, Any]]
    activity_start: int  # absolute cursor of the first returned entry
    activity_cursor: int  # absolute cursor just past the last returned entry
    activity_gap: bool  # the requested cursor pointed at evicted entries
    output_tail: str
    output_tail_offset: int  # absolute offset of the first tail character
    output_total: int  # total output produced, including evicted text
    # Absolute offset where the newest message starts: the final reply of a run
    # that has finished. None before any text, and for runs saved without it.
    reply_offset: int | None
    task: str  # the instructions the run was started with, bounded
