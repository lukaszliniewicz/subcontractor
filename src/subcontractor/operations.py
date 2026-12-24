"""Run-control operations shared by MCP tools and local operator surfaces.

Every caller that steers, answers, cancels or re-models a run goes through
these methods so that profile-use fencing is applied identically.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from subcontractor.child_agents import READ_ONLY_SUBAGENTS, normalise_subagents

if TYPE_CHECKING:
    from typing import Any

    from subcontractor.controller import Delivery, OpenCodeController
    from subcontractor.profile_store import ProfileStore
    from subcontractor.profile_uses import ProfileUse

DELIVERIES = frozenset({"steer", "queue", "interrupt"})
PERMISSION_RESPONSES = frozenset({"once", "always", "reject"})
# What a dismissed question tells the agent unless the caller says otherwise.
# Modelled on OpenCode's own wording for runs that cannot ask, so the agent
# carries on instead of stopping.
DEFAULT_DISMISS_MESSAGE = (
    "Nobody will answer this question. Make reasonable assumptions, state them "
    "in your reply, and continue."
)
MAX_DISMISS_MESSAGE_CHARS = 4000
MAX_ANSWER_CHARS = 20_000
MAX_ANSWER_ITEMS = 100
MAX_ANSWER_KEY_CHARS = 200
MAX_SAFE_INTEGER = 2**53 - 1


def _is_valid_unicode(text: str) -> bool:
    """Whether ``text`` is encodable, i.e. holds no lone surrogates."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _number_answer(key: str, value: float) -> float:
    if isinstance(value, int):
        # Larger integers lose precision in OpenCode's JavaScript numbers.
        if abs(value) > MAX_SAFE_INTEGER:
            message = f"answer for {key} is too large a number"
            raise ValueError(message)
        return value
    if not math.isfinite(value):
        message = f"answer for {key} must be a finite number"
        raise ValueError(message)
    return value


def _answer_value(key: str, value: object) -> object:
    """Check one answer value; return None to leave the field unanswered."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return _number_answer(key, value)
    if isinstance(value, str):
        if not value.strip():
            return None
        if len(value) > MAX_ANSWER_CHARS or not _is_valid_unicode(value):
            message = f"answer for {key} is too long or not valid text"
            raise ValueError(message)
        return value
    if isinstance(value, list):
        items = cast("list[object]", value)
        if len(items) > MAX_ANSWER_ITEMS or not all(
            isinstance(item, str)
            and len(item) <= MAX_ANSWER_CHARS
            and _is_valid_unicode(item)
            for item in items
        ):
            message = (
                f"answer for {key} must be a list of at most {MAX_ANSWER_ITEMS} texts"
            )
            raise ValueError(message)
        chosen = [item for item in cast("list[str]", items) if item.strip()]
        return chosen or None
    message = f"answer for {key} must be text, a list of texts, a number or true/false"
    raise ValueError(message)


def normalise_answers(answers: object) -> dict[str, Any]:
    """Validate answers keyed by form field; blank answers are left out.

    Raises ``ValueError`` with a caller-facing reason. OpenCode still checks
    the answers against the form (options, required fields, types).
    """
    if not isinstance(answers, dict):
        message = (
            "answers must be an object mapping field keys (q0, q1, ...) to answers"
        )
        raise ValueError(message)  # noqa: TRY004 - caller-facing validation
    chosen: dict[str, Any] = {}
    for key, value in cast("dict[object, object]", answers).items():
        if (
            not isinstance(key, str)
            or not key
            or len(key) > MAX_ANSWER_KEY_CHARS
            or not _is_valid_unicode(key)
        ):
            message = "answer keys must be the form's field keys, such as q0"
            raise ValueError(message)
        checked = _answer_value(key, value)
        if checked is not None:
            chosen[key] = checked
    if not chosen:
        message = "answers must answer at least one field; to decline, dismiss instead"
        raise ValueError(message)
    return chosen


def _answer_request(
    answers: object, *, dismiss: bool, message: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Return checked answers, or the dismissal text; raise ``ValueError``."""
    if dismiss:
        if answers is not None:
            reason = "give answers or dismiss, not both"
            raise ValueError(reason)
        dismissal = (message or "").strip() or DEFAULT_DISMISS_MESSAGE
        if len(dismissal) > MAX_DISMISS_MESSAGE_CHARS or not _is_valid_unicode(
            dismissal
        ):
            reason = (
                f"message must be valid text of at most {MAX_DISMISS_MESSAGE_CHARS} "
                "characters"
            )
            raise ValueError(reason)
        return None, dismissal
    if message is not None and message.strip():
        reason = "message is only sent when dismissing; answers go in answers"
        raise ValueError(reason)
    if answers is None:
        reason = "answers are required unless dismiss is true"
        raise ValueError(reason)
    return normalise_answers(answers), None


@dataclass(frozen=True, slots=True)
class RunOperations:
    """Apply one profile-use fencing policy to all run-control actions."""

    controller: OpenCodeController
    profile_store: ProfileStore

    async def reserve_profile_for_run(self, run_id: str) -> ProfileUse | None:
        """Fence resumed agent activity against cross-deployment profile changes."""
        agent, was_managed = self.controller.profile_for_run(run_id)
        if not agent.startswith("mcp-"):
            return None
        reservation = await asyncio.to_thread(self.profile_store.reserve_use, agent)
        if reservation is None and was_managed:
            message = "MCP-managed profile was removed; refusing to restart its run"
            raise ValueError(message)
        return reservation

    async def message(self, run_id: str, message: str, delivery: str) -> dict[str, Any]:
        """Send additional instructions to a run with profile-use fencing."""
        if delivery not in DELIVERIES:
            return {"ok": False, "error": "delivery must be steer, queue, or interrupt"}
        if not _is_valid_unicode(message):
            # Refuse before dispatch: the HTTP client cannot encode it, and an
            # interrupt would already have stopped the agent's turn.
            return {"ok": False, "error": "message contains invalid Unicode"}
        reservation = None
        try:
            selected_run = run_id.strip()
            reservation = await self.reserve_profile_for_run(selected_run)
            result = await self.controller.message(
                selected_run,
                message,
                cast("Delivery", delivery),
                profile_use=reservation,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if reservation is not None and not reservation.attached:
                await self.controller.release_unattached_profile(reservation)
        return result

    async def respond(
        self, run_id: str, request_id: str, response: str
    ) -> dict[str, Any]:
        """Answer a pending permission request with profile-use fencing."""
        if response not in PERMISSION_RESPONSES:
            return {"ok": False, "error": "response must be once, always, or reject"}
        reservation = None
        try:
            selected_run = run_id.strip()
            reservation = await self.reserve_profile_for_run(selected_run)
            result = await self.controller.reply_permission(
                selected_run,
                request_id.strip(),
                cast("Any", response),
                profile_use=reservation,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if reservation is not None and not reservation.attached:
                await self.controller.release_unattached_profile(reservation)
        return result

    async def answer(
        self,
        run_id: str,
        input_id: str,
        answers: object = None,
        *,
        dismiss: bool = False,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Answer or dismiss a pending input form with profile-use fencing.

        ``answers`` maps field keys to answers. ``dismiss`` declines instead,
        telling the agent ``message`` or, when it is blank, the default.
        """
        try:
            chosen, dismissal = _answer_request(
                answers, dismiss=dismiss, message=message
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        reservation = None
        try:
            selected_run = run_id.strip()
            reservation = await self.reserve_profile_for_run(selected_run)
            result = await self.controller.answer_input(
                selected_run,
                input_id.strip(),
                answers=chosen,
                dismiss_message=dismissal,
                profile_use=reservation,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if reservation is not None and not reservation.attached:
                await self.controller.release_unattached_profile(reservation)
        return result

    async def cancel(self, run_id: str) -> dict[str, Any]:
        """Cancel an active run, including known child sessions."""
        try:
            result = await self.controller.cancel(run_id.strip())
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result["workspace_quiescence"] = "unverified"
        return result

    async def switch_model(self, run_id: str, model: str) -> dict[str, Any]:
        """Switch the model used by a run's subsequent provider turns."""
        try:
            result = await self.controller.switch_run_model(run_id.strip(), model)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return result

    async def set_subagents(self, run_id: str, subagents: object) -> dict[str, Any]:
        """Change whether a run's root session may start subagents.

        ``inherit`` on a read-only managed profile keeps it to ``explore``,
        as at launch: profile files written before that rule lack it.
        """
        try:
            run_id = run_id.strip()
            setting = normalise_subagents(subagents)
            agent, _ = self.controller.profile_for_run(run_id)
            if (
                setting == "inherit"
                and agent.startswith("mcp-")
                and await asyncio.to_thread(self._read_only_profile, agent)
            ):
                setting = READ_ONLY_SUBAGENTS
            return await self.controller.set_subagents(run_id, setting)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def set_run_limit(self, value: object) -> dict[str, Any]:
        """Change how many runs may be active at once."""
        try:
            return await self.controller.set_run_limit(value)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def set_default_model(self, value: object) -> dict[str, Any]:
        """Choose the model of new runs that name none."""
        try:
            return await self.controller.set_default_model(value)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def set_compaction_model(self, value: object) -> dict[str, Any]:
        """Choose which model writes compaction summaries for runs."""
        try:
            return await self.controller.set_compaction_model(value)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def set_stall_minutes(self, value: object) -> dict[str, Any]:
        """Set how long a busy run may stay silent before it is resumed."""
        try:
            return await self.controller.set_stall_minutes(value)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def set_opencode_database(self, value: object) -> dict[str, Any]:
        """Choose whether OpenCode shares its usual database or gets its own."""
        try:
            return await self.controller.set_opencode_database(value)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def set_codex(self, value: object) -> dict[str, Any]:
        """Turn runs in Codex on or off."""
        try:
            return await self.controller.set_codex(value)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _read_only_profile(self, agent: str) -> bool:
        try:
            return bool(self.profile_store.get(agent)["read_only"])
        except ValueError:
            return False

    async def delete(self, run_id: str) -> dict[str, Any]:
        """Delete a stopped run with its OpenCode sessions and run record."""
        try:
            return await self.controller.delete_run(run_id.strip())
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
