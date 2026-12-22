"""Permission rules of managed profiles, and which MCP tools they may use.

OpenCode offers MCP tools in one of two ways. While a profile may use
``execute``, it gets that one tool and finds the MCP tools it needs from there.
Without ``execute``, OpenCode sends the full definition of every MCP tool the
profile is not denied, with every request. A profile must therefore never deny
``execute`` alone: the rules here deny everything and then allow by name.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple, cast

from child_agents import READ_ONLY_SUBAGENTS

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# As an entry of its own: every MCP server, OpenCode's normal behaviour.
ALL_SERVERS = "*"
MAX_MCP_ENTRIES = 64
_SERVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
_TOOL = re.compile(r"[A-Za-z0-9_.*-]{1,128}")
# OpenCode names a tool's permission <server>_<tool>, with these replaced.
_UNSAFE = re.compile(r"[^A-Za-z0-9_*-]")

# Everything else is denied, which includes the tools OpenCode has besides the
# usual ones, such as starting sessions, scheduling and generating images.
_READING = ("read", "grep", "glob", "webfetch", "websearch", "question")
_WRITING = ("edit", "shell", "skill")
# "* allow" in OpenCode's defaults is followed by these; so is ours.
_SECRET_FILES = (
    ("*.env", "ask"),
    ("*.env.*", "ask"),
    ("*.env.example", "allow"),
)


class Rule(NamedTuple):
    """One OpenCode permission rule; the last one that matches decides."""

    action: str
    resource: str
    effect: str


def _split(entry: str) -> tuple[str, str | None]:
    """Split ``server`` or ``server/tool``; None stands for the whole server."""
    server, separator, tool = entry.partition("/")
    server, tool = server.strip(), tool.strip()
    if _SERVER.fullmatch(server) is None or (
        separator and _TOOL.fullmatch(tool) is None
    ):
        message = (
            f"not an MCP server or tool: {entry[:80]!r}; use 'server' or "
            "'server/tool', where the tool may contain *"
        )
        raise ValueError(message)
    return server, None if not tool.strip("*") else tool


def normalise_mcp(value: object, *, read_only: bool) -> list[str] | None:
    """Validate a profile's MCP access; None means that nothing was chosen.

    A profile that may write then has OpenCode's normal access to every
    server, a read-only one has none.
    """
    if value is None:
        return None
    if not isinstance(value, list | tuple) or not all(
        isinstance(item, str) for item in cast("Iterable[object]", value)
    ):
        message = "mcp must be a list of 'server' or 'server/tool' names"
        raise ValueError(message)
    items = [item.strip() for item in cast("Sequence[str]", value)]
    if len(items) > MAX_MCP_ENTRIES:
        message = f"at most {MAX_MCP_ENTRIES} mcp entries may be given"
        raise ValueError(message)
    if ALL_SERVERS in items and not read_only:
        return None
    if ALL_SERVERS in items:
        whole = ALL_SERVERS
    else:
        entries = {_split(item) for item in items}
        servers = {server for server, tool in entries if tool is None}
        whole = min(servers, default=None)
        if whole is None or not read_only:
            return sorted(
                server if tool is None else f"{server}/{tool}"
                for server, tool in entries
                if tool is None or server not in servers
            )
    message = (
        f"a read-only profile cannot have all tools of {whole!r}, because some "
        "may change things; name the ones it needs, such as 'server/get_item' "
        "or 'server/list_*'"
    )
    raise ValueError(message)


def mcp_servers(mcp: Sequence[str] | None) -> list[str]:
    """Names of the servers a profile's MCP access mentions."""
    return sorted({_split(entry)[0] for entry in mcp or ()})


def _mcp_rules(mcp: Sequence[str]) -> list[Rule]:
    """Allow the chosen tools, found and called through ``execute``."""
    if not mcp:
        return []
    rules = [Rule("execute", "*", "allow")]
    for entry in mcp:
        server, tool = _split(entry)
        name = _UNSAFE.sub("_", f"{server}_{tool or '*'}")
        rules.append(Rule(name, "*", "allow"))
    for server in mcp_servers(mcp):
        # A server's own guides, which its instructions often point to.
        rules += [
            Rule("opencode_list_mcp_resources", server, "allow"),
            Rule("opencode_read_mcp_resource", f"{server}:*", "allow"),
        ]
    return rules


def permission_rules(*, read_only: bool, mcp: Sequence[str] | None) -> list[Rule]:
    """Rules for a profile; ``[]`` leaves OpenCode's normal permissions."""
    if not read_only and mcp is None:
        return []
    actions = _READING if read_only else (*_READING, *_WRITING)
    # A child session follows its own agent's rules, so a general-purpose
    # subagent could edit on a read-only profile's behalf.
    subagents = READ_ONLY_SUBAGENTS if read_only else ("*",)
    return [
        Rule("*", "*", "deny"),
        *(Rule(action, "*", "allow") for action in actions),
        *(Rule("read", resource, effect) for resource, effect in _SECRET_FILES),
        Rule("external_directory", "*", "allow"),
        *(Rule("subagent", name, "allow") for name in subagents),
        *_mcp_rules(mcp or ()),
    ]
