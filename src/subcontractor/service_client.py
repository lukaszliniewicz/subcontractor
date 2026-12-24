"""Talk to a running Subcontractor service from the command line."""

from __future__ import annotations

import json
import socket
from typing import TYPE_CHECKING, Any, cast

from mcp import Client
from mcp.types import TextContent

if TYPE_CHECKING:
    from mcp.types import CallToolResult

DEFAULT_PORT = 8090
DEFAULT_DASHBOARD_PORT = 8095
_CALL_TIMEOUT_S = 70.0


def service_url(port: int) -> str:
    """Return the MCP address of a service on this machine."""
    return f"http://127.0.0.1:{port}/mcp"


def port_in_use(port: int) -> bool:
    """Whether anything on this machine listens on the port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def tool_payload(response: CallToolResult) -> dict[str, Any]:
    """Decode the JSON object that this service's tools answer with."""
    text = next(
        (entry.text for entry in response.content if isinstance(entry, TextContent)),
        None,
    )
    if text is None or response.is_error:
        message = text or "the tool returned no text result"
        raise RuntimeError(message)
    payload = json.loads(text)
    if not isinstance(payload, dict):
        message = "the tool did not return a JSON object"
        raise TypeError(message)
    return cast("dict[str, Any]", payload)


async def call(url: str, tool: str, **arguments: object) -> dict[str, Any]:
    """Call one tool of the service at ``url``."""
    async with Client(url, read_timeout_seconds=_CALL_TIMEOUT_S) as client:
        return tool_payload(await client.call_tool(tool, arguments))


async def is_subcontractor(url: str) -> bool:
    """Whether the server at ``url`` is this service, whatever its version."""
    try:
        async with Client(url, read_timeout_seconds=10) as client:
            tools = {tool.name for tool in (await client.list_tools()).tools}
    except Exception:  # noqa: BLE001 - anything else listening there may answer anyhow
        return False
    return {"run_agent", "wait_agent", "doctor"} <= tools
