"""Wait for an existing MCP run without waking a calling model on every update."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
from time import monotonic
from typing import TYPE_CHECKING, cast

from mcp import Client
from mcp.types import TextContent

if TYPE_CHECKING:
    from typing import Any

    from mcp.types import CallToolResult

DEFAULT_URL = "http://127.0.0.1:8090/mcp"
DEFAULT_WAIT_S = 42.0
DEFAULT_STALL_S = 5400.0
REQUEST_GRACE_S = 8.0
MIN_REQUEST_INTERVAL_S = 5.0
STATUS_EXIT_CODES = {
    "completed": 0,
    "failed": 1,
    "cancelled": 1,
    "interrupted": 1,
    "needs_input": 2,
    "needs_permission": 2,
    "cancel_unconfirmed": 2,
}
STALE_EXIT_CODE = 3
CLIENT_ERROR_EXIT_CODE = 4
# Completed, but the snapshot flags a problem (an empty or hand-over reply,
# a compaction loop): the result needs a look before it is used.
FLAGGED_EXIT_CODE = 5
INTERRUPTED_EXIT_CODE = 130


def _seconds(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        message = "expected a positive number of seconds"
        raise argparse.ArgumentTypeError(message)
    return number


def _snapshot_payload(response: CallToolResult) -> dict[str, Any]:
    text = next(
        (entry.text for entry in response.content if isinstance(entry, TextContent)),
        None,
    )
    if text is None or response.is_error:
        message = text or "wait_agent returned no text result"
        raise RuntimeError(message)
    payload = json.loads(text)
    if not isinstance(payload, dict):
        message = "wait_agent did not return a JSON object"
        raise TypeError(message)
    return cast("dict[str, Any]", payload)


def _exit_code(snapshot: dict[str, Any]) -> int | None:
    """The exit code for a run that has stopped or needs attention, else None."""
    status = snapshot.get("status")
    if status == "completed" and snapshot.get("flags"):
        return FLAGGED_EXIT_CODE
    return STATUS_EXIT_CODES.get(status) if isinstance(status, str) else None


async def _wait(
    client: Client,
    run_id: str,
    *,
    wait_s: float,
    stall_s: float,
    attention_mode: bool = False,
) -> tuple[int, dict[str, Any]]:
    cursor = 0
    progress = (0, 0)
    last_progress = monotonic()
    while True:
        started = monotonic()
        arguments = {"run_id": run_id, "cursor": cursor, "wait_s": wait_s}
        if attention_mode:
            arguments["until"] = "attention"
        response = await client.call_tool(
            "wait_agent",
            arguments,
            read_timeout_seconds=wait_s + REQUEST_GRACE_S,
        )
        snapshot = _snapshot_payload(response)
        status = snapshot.get("status")
        next_cursor = snapshot.get("cursor", cursor)
        if not isinstance(next_cursor, int) or next_cursor < cursor:
            message = "wait_agent returned an invalid activity cursor"
            raise ValueError(message)
        code = _exit_code(snapshot)
        if code is not None:
            return code, snapshot
        if snapshot.get("wait_reason") == "service_closing":
            return CLIENT_ERROR_EXIT_CODE, snapshot
        if status != "running":
            message = snapshot.get("error") or "wait_agent returned no run status"
            raise RuntimeError(message)
        now = monotonic()
        observed = (
            snapshot.get("activity_end", next_cursor),
            snapshot.get("output_chars", 0),
        )
        if observed != progress:
            last_progress = now
            progress = observed
        cursor = next_cursor
        if now - last_progress >= stall_s:
            return STALE_EXIT_CODE, {
                "ok": False,
                "run_id": run_id,
                "status": "stalled",
                "last_run_status": status,
                "cursor": cursor,
                "message": "No new activity was observed; the run was not cancelled.",
            }
        remaining = MIN_REQUEST_INTERVAL_S - (now - started)
        if remaining > 0:
            await asyncio.sleep(remaining)


async def _run(
    url: str,
    run_id: str,
    *,
    wait_s: float,
    stall_s: float,
    timeout_s: float | None,
) -> tuple[int, dict[str, Any]]:
    async with (
        asyncio.timeout(timeout_s),
        Client(url, read_timeout_seconds=wait_s + REQUEST_GRACE_S) as client,
    ):
        tools = await client.list_tools()
        attention_mode = any(
            tool.name == "wait_agent"
            and "until" in tool.input_schema.get("properties", {})
            for tool in tools.tools
        )
        return await _wait(
            client,
            run_id,
            wait_s=wait_s,
            stall_s=stall_s,
            attention_mode=attention_mode,
        )


def main() -> int:
    """Print one JSON result on completion, intervention, stall or client failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", help="Existing run ID returned by run_agent")
    parser.add_argument(
        "--url", default=os.getenv("OPENCODE_SUBAGENTS_URL", DEFAULT_URL)
    )
    parser.add_argument("--wait-s", type=_seconds, default=DEFAULT_WAIT_S)
    parser.add_argument("--stall", type=_seconds, default=DEFAULT_STALL_S)
    parser.add_argument("--timeout", type=_seconds)
    parser.add_argument("--output", action="store_true", help="Include retained output")
    args = parser.parse_args()
    try:
        code, result = asyncio.run(
            _run(
                args.url,
                args.run_id,
                wait_s=args.wait_s,
                stall_s=args.stall,
                timeout_s=args.timeout,
            )
        )
    except TimeoutError:
        code = STALE_EXIT_CODE
        result = {
            "ok": False,
            "run_id": args.run_id,
            "status": "timed_out",
            "message": "The waiter timed out; the run was not cancelled.",
        }
    except KeyboardInterrupt:
        return INTERRUPTED_EXIT_CODE
    except Exception as error:  # noqa: BLE001 - CLI boundary emits one machine-readable result
        code = CLIENT_ERROR_EXIT_CODE
        result = {
            "ok": False,
            "run_id": args.run_id,
            "status": "client_error",
            "error": f"{type(error).__name__}: {error}",
        }
    result.pop("activity", None)
    result.pop("child_sessions", None)
    if not args.output:
        result.pop("output_text", None)
    sys.stdout.write(f"{json.dumps(result)}\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
