# Agent profiles

A profile tells an agent what it is for and what it may do. OpenCode brings some:
`plan` looks and reports, `build` changes files. For most work these two are enough,
because the task itself carries the instructions. Create a profile when an agent
needs particular tools or standing instructions, or must not change anything: `plan`
cannot use the editing tools on your project, but it can run shell commands.

Use a separate Git worktree for each agent that writes to the same repository, and
have another agent review changes that matter before you push them.

## Creating and changing profiles

OpenCode keeps profiles as Markdown files in `~/.config/opencode/agent/`.
`create_profile` adds one named `mcp-<name>.md`. `update_profile` and
`delete_profile` work only on profiles made this way: files you wrote yourself, or
edited since, are listed but never touched.

- **Read-only by default.** Such a profile can read and search files and the web, ask
  questions and start OpenCode's `explore` subagent. It has no editing tools and no
  shell. `explore`, though, follows OpenCode's own rules, which let it run shell
  commands: start the run with `subagents="none"`, or deny `shell` for `explore` in
  OpenCode's configuration, if that must not happen.
- **`read_only=false`** gives the profile OpenCode's normal permissions, for work that
  changes files. It cannot allow what your configuration forbids, apart from the
  exceptions [below](#mcp-tools-of-a-profile).
- **Instructions, description, model and a limit of steps** are optional. Without a
  model, a profile uses the service's default.
- **Changing one** needs its current revision from `get_profile`, and deleting one
  needs `confirm=true`. Neither is possible while a run uses the profile. OpenCode
  notices changes without a restart.
- **Agents of a project.** `list_agents(path="/path/to/project")` includes the ones
  that only this project defines, with the model each would use.

The folder belongs to your user, so a change affects every service and OpenCode
window that reads it.

## MCP tools of a profile

`create_profile(mcp=[...])` and `update_profile(mcp=[...])` choose the MCP
tools a profile may use. An entry is a server as named in OpenCode's
configuration, or `server/tool`, where the tool may contain `*`:

```json
{"mcp": ["tracker/get_task", "tracker/list_*", "docs-search/query"]}
```

| `mcp` | `read_only=true` (default) | `read_only=false` |
| --- | --- | --- |
| omitted | no MCP tools | every server, OpenCode's normal permissions |
| `[]` | no MCP tools | no MCP tools |
| `["server/tool"]` | these tools | these tools |
| `["server"]` | refused | all tools of this server |
| `["*"]` | refused | every server |

- The agent finds the tools it needs through OpenCode's `execute` tool, however
  many servers you name. Their definitions do not fill its context, except
  those of servers set to `codemode: false`, which OpenCode always sends in
  full. It gets the instructions and resources of the named servers only.
- A read-only profile needs its tools named because a whole server usually has
  tools that change things, and OpenCode does not tell this service which. The
  names are taken as given: choose tools that only read, and mind what a `*`
  covers.
- Scripts run by `execute` can also send web requests, including `POST`, to any
  address `webfetch` may open. A read-only profile without MCP tools has no
  `execute`.
- With `mcp` set, a profile with `read_only=false` keeps its file, shell, web,
  skill and subagent tools. OpenCode's own tools for sessions, schedules and
  images are left out. A subagent follows its own agent's rules.
- The result carries a `warning` when OpenCode has no such server, when it is
  not connected, or when another server's tools have names that match too.

A profile's rules come after those in `opencode.json` and override them. A
read-only profile therefore reads every file except `.env` ones without asking,
even where your configuration denies it. A profile with `read_only=false` and
`mcp` overrides your rules for MCP tools and allows `external_directory`; all
others still apply. If you restrict `external_directory`, leave `mcp` out of such
profiles.

Before version 0.12.0, a read-only profile denied `edit`, `shell` and `execute`
and nothing else. Without `execute`, OpenCode puts the definition of every MCP
tool into every request, and those tools could be called. With many servers,
such runs start with most of their context window used and compact again and
again. The service rewrites these profiles when it starts. One that is reserved
by a run stays as it is and is logged; `list_profiles` shows it as `outdated`,
and any `update_profile` call renews it once the reservation is gone. If several
services share the profile directory, upgrade them together. An older version
drops the `mcp` choice of any profile it updates, so after going back to one, set
`OPENCODE_SUBAGENTS_PROFILE_MUTATIONS_ENABLED=0` or leave these profiles alone.

## Several services and crash recovery

Services that share a profile folder coordinate through files in it: a manifest of
the profiles made here (`.subagents-managed-profiles.json`, with a mirror), a journal
of the change in progress, and a register of which run uses which profile
(`.subagents-profile-uses.sqlite3`).

- **Changes survive a crash.** An interrupted change is completed or undone at the
  next profile operation. If both the manifest and its mirror are damaged, all
  changes are refused until someone has repaired them. Files that were edited by
  hand, or made elsewhere, are never overwritten.
- **A profile in use cannot be changed.** A run reserves its profile before its
  session exists and releases it when its end is confirmed and saved. A new message
  to the run reserves it again. If the service cannot tell whether a prompt arrived
  or a session stopped, it keeps the reservation.
- **After a crash**, `list_profile_uses` shows the reservations and
  `reconcile_profile_uses` releases those whose run is known to have ended.
- **In an emergency**, `administrative_release_profile_use` releases one reservation
  by hand. The host has to allow it with
  `OPENCODE_SUBAGENTS_ALLOW_FORCED_PROFILE_RELEASE=1`, and the call needs the exact
  reservation, a named reviewer, a reason and the confirmation that you checked the
  sessions yourself. `list_profile_release_audit` keeps a record.

The register covers one machine, and only services that know about it. When you
upgrade several services one after another, set
`OPENCODE_SUBAGENTS_PROFILE_MUTATIONS_ENABLED=0` on the new one until the last has
followed.
