"""Permission rules of managed profiles, and which MCP tools they may use.

OpenCode offers MCP tools in one of two ways. While a profile may use
``execute``, it gets that one tool and finds the MCP tools it needs from there.
Without ``execute``, OpenCode sends the full definition of every MCP tool the
profile is not denied, with every request. A profile must therefore never deny
``execute`` alone.

These rules follow those of OpenCode's configuration and override them, so a
rule here should not touch more than it has to.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple, cast

from subcontractor.child_agents import READ_ONLY_SUBAGENTS

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# As an entry of its own: every MCP server, OpenCode's normal behaviour.
ALL_SERVERS = "*"
MAX_MCP_ENTRIES = 64
_SERVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
_TOOL = re.compile(r"[A-Za-z0-9_.*-]{1,128}")
# OpenCode names a tool's permission <server>_<tool>, with these replaced.
_UNSAFE = re.compile(r"[^A-Za-z0-9_*-]")

# OpenCode's own permissions that look like <server>_<tool>, up to the first _.
_BUILT_IN = frozenset(
    {
        "artifact",
        "automation",
        "doom",
        "external",
        "generate",
        "machine",
        "opencode",
    }
)

# Everything else is denied, which includes the tools OpenCode has besides the
# usual ones, such as starting sessions, scheduling and generating images.
_READING = ("read", "grep", "glob", "webfetch", "websearch", "question")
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
    if (
        _SERVER.fullmatch(server) is None
        or _UNSAFE.sub("_", server).partition("_")[0] in _BUILT_IN
        or (separator and _TOOL.fullmatch(tool) is None)
    ):
        message = (
            f"not an MCP server or tool: {entry[:80]!r}; use 'server' or "
            "'server/tool', where the tool may contain *"
        )
        raise ValueError(message)
    return server, tool if tool.strip("*") else None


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
    entries = {_split(item) for item in items if item != ALL_SERVERS}
    if ALL_SERVERS in items:
        if not read_only:
            return None
        whole = ALL_SERVERS
    else:
        servers = {server for server, tool in entries if tool is None}
        # Every tool with a _ in its name fits "*_*", which names none either.
        unnamed = {server for server, tool in entries if not (tool or "").strip("*_.-")}
        whole = min(unnamed, default=None)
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
    """Names of the servers that a normalised choice mentions."""
    return sorted({_split(entry)[0] for entry in mcp or ()})


def shares_prefix(server: str, other: str) -> bool:
    """Whether a rule for one server's tools can match those of another.

    The tools of ``my.docs``, ``my_docs`` and ``my_docs_old`` all have names
    that begin with ``my_docs_``, and a rule sees nothing but the name.
    """
    return _UNSAFE.sub("_", f"{other}_").startswith(_UNSAFE.sub("_", f"{server}_"))


def _mcp_rules(mcp: Sequence[str]) -> list[Rule]:
    """Allow the chosen tools and their servers' resources."""
    rules: list[Rule] = []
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
    chosen = _mcp_rules(mcp or ())
    if not read_only:
        if mcp is None:
            return []
        # The name of every MCP tool has a _. Denying those leaves the rules for
        # files, shell, web and execute as OpenCode's configuration has them.
        # Only external_directory has one too. A pattern cannot leave it out, so
        # it gets OpenCode's default again, whatever the configuration says.
        return [
            Rule("*_*", "*", "deny"),
            Rule("external_directory", "*", "allow"),
            *chosen,
        ]
    return [
        Rule("*", "*", "deny"),
        *(Rule(action, "*", "allow") for action in _READING),
        *(Rule("read", resource, effect) for resource, effect in _SECRET_FILES),
        Rule("external_directory", "*", "allow"),
        # A child session follows its own agent's rules, so a general-purpose
        # subagent could edit on this profile's behalf.
        *(Rule("subagent", name, "allow") for name in READ_ONLY_SUBAGENTS),
        *([Rule("execute", "*", "allow")] if chosen else []),
        *chosen,
    ]
