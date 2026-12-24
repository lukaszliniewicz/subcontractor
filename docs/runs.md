# Working with runs

This is what the agent you work with sees and does. A *run* is one job handed to an
agent: it has an ID, keeps going when nobody waits for it and can be continued after
it has finished.

## Tools

| Tool | Purpose |
| --- | --- |
| `doctor` | Check the local runtime and OpenCode v2 API; show up to five retained run failures |
| `find_paths` | Find candidate working directories within configured roots |
| `list_agents` | List native agent profiles with configured and effective models |
| `find_models` | Look up a model's exact ID by name (`"kimi k3"`, `"sonnet 5.5"`), with price, context and variants |
| `check_quota` | Say whether a model's quota allows new runs, and how much of the OpenCode Go or Codex allowance is used |
| `list_models`, `configure_models` | Show the model policy and per-provider counts; manage the persistent default, allowlist, fallbacks and access mode |
| `switch_agent_model` | Change the model of a saved run for its *subsequent* turns |
| `list_profiles`, `get_profile` | Inspect reusable MCP-managed profiles |
| `create_profile`, `update_profile`, `delete_profile` | Safely manage only MCP-owned agent profiles |
| `list_profile_uses`, `reconcile_profile_uses` | Inspect and reconcile durable reservations that protect profiles across deployments |
| `run_agent` | Start an agent, returning a durable `run_id`; `subagents` decides whether it may start subagents |
| `list_runs` | List saved runs by status; use a bounded page for large inventories |
| `recover_run` | Refresh a saved run using its previous ID |
| `wait_agent` | Wait for an outcome, a decision, or incremental activity |
| `get_agent_output` | Read retained output in bounded, offset-addressable slices |
| `message_agent` | Queue, steer, or interrupt with new instructions |
| `respond_agent` | Answer a pending permission for a root or nested child |
| `answer_agent` | Answer or dismiss a question the agent (or an MCP server) is waiting on |
| `cancel_agent` | Attempt to stop the root, its descendants and their OpenCode-managed background jobs |
| `set_agent_subagents` | Allow, forbid or limit the subagents a run may start, from its next turn |
| `delete_agent` | Permanently delete a stopped run: its OpenCode sessions, subagents included, and its record |
| `configure_service` | Read or change service settings: how many runs may be active at once, which model writes compaction summaries, whether models of Codex are offered, and others |
| `open_dashboard` | Return a single-use link that signs a browser on this machine into the dashboard |

## Finding runs

To find runs without reading the whole list, use
`list_runs(status="interrupted", limit=20)` or another status. A filtered
request without an explicit limit returns up to 50 runs. Pass `next_cursor`
back as `cursor` with the same status filter until it is `null`; the cursor
still works if retention removes the previous page's last run. Calls with no
arguments keep returning the entire inventory. `doctor.recent_failed_runs`
shows the most recently started failed runs still retained, including any
recorded provider error. `doctor.api_ok` checks the OpenCode API; neither
field is a live test of a provider's quota.

## Background work

An idle agent turn can still have
OpenCode jobs running or completion notices waiting to be handed off. The run
stays `running` while those jobs or notices remain, with a
`background_jobs_pending` count after inspection. This keeps its concurrency
slot and profile reservation, including for a deliberately long-lived shell.
If the job API cannot be verified, the service withholds a new terminal
outcome; `doctor.background_jobs_api` reports whether it can read that API.
Non-live snapshots and cancellation results still report
`workspace_quiescence: "unverified"`. Processes detached outside OpenCode's
records may still use the worktree; verify separately before removing it.

## Waiting for a result

An OpenCode run continues after its MCP request returns. If the calling model
has independent work, launch with `run_agent(wait_s=0)`, save the run ID, and
check it at the next point where its answer matters. Don't ask a model for
status every few seconds. Each tool result can trigger a new model decision
over the conversation, even when cached input lowers the token cost. The
server's own checks of OpenCode do not make those model calls.

If you need a result shortly, use one wait with a budget within the client's
tool-call timeout, leaving room for network and framework overhead. The
default server budget is 42 seconds; a client with a 30-second
tool deadline might use `wait_agent(run_id, wait_s=20, until="attention")`.
This waits for an outcome or decision, such as a permission request, agent
question, failure, or completion. It returns `wait_reason="deadline"` with
the latest snapshot if nothing needs attention. While the service monitor
is running, this mode follows its observations without starting additional
native polls. Clients that support longer tool calls can request a longer
attention wait, up to 600 seconds by default
(`OPENCODE_SUBAGENTS_MAX_ATTENTION_WAIT_S`). The compatibility default,
`until="activity"`, also wakes for new progress and is capped at 50 seconds
by default. `doctor` reports the configured limits. A zero-second attention
wait reads the cached snapshot; a zero-second activity wait requests a
refresh. The monitor usually observes changes on its next sweep (every
10 seconds by default, plus any sweep delays), so a very short cached wait
may miss a just-completed turn.

Use `run_agent(..., until="attention")` when you also want to wait for an
outcome on launch. The wait budget is not a hard upper bound on launch:
the initial OpenCode dispatch can outlast it when opening a working
directory. A tool timeout is not a run timeout. Keep the run ID and last
cursor, then resume waiting on that run. If launch timed out before returning
its ID, check the saved inventory before resending.

For a long task, prefer a single background wait when your host can notify you
on shell-job completion. That lets the host wake the model for a result or a
request for input. If the host supports neither a long tool call nor a
background-job notification, defer to a useful later checkpoint rather than
chaining short waits. Check progress immediately only when a human is
watching or when you're investigating a specific suspected stall.

Run this command as a background job in a host that can notify you when it
exits:

```sh
subcontractor wait run_123 --stall 5400 --timeout 14400
```

It connects to the MCP HTTP endpoint and prints one JSON result. It prefers
attention waits and also works with earlier servers using activity waits.
Run it from the calling host or parent session: running it inside the very
OpenCode run it is waiting for would keep that run alive.
Set `--url` for a different endpoint,
`--wait-s` to match the connection's request budget, or `--output` to include
the retained output in that final result. Exit codes: `0` completed;
`1` failed, cancelled or interrupted; `2` requires attention
(permission, input or unconfirmed
cancellation); `3` the waiter timed out or saw no progress for `--stall`
seconds; `4` client or protocol error; `5` completed but flagged (see
below); `130` interrupted locally. A stall
is a lack of observable progress, and stopping the waiter does not stop
the run.

## Questions from agents

An agent can stop and ask: OpenCode's `question` tool, and MCP servers that
request input through elicitation, both open an OpenCode *form* and wait for it
to be settled. Built-in agents may ask without any permission prompt, so such a
run used to look `running` indefinitely. The service now polls forms for the
root session and every known child, alongside permissions, and reports:

- `status: "needs_input"`, with precedence `needs_permission` > `needs_input` >
  `running`. The run keeps its concurrency slot and profile reservation, and
  `ok` stays true. `wait_agent` and `run_agent` return as soon as it appears.
- `pending_inputs` in the snapshot: one entry per form, with `id`,
  `session_id` (root or child), `kind` (`question` or `mcp-elicitation`),
  `title`, `server` and `message` for elicitation, and `fields` as OpenCode
  describes them (`key`, `type`, `title`, `description`, `options`, `custom`,
  `required` and so on), bounded in size. A form cut down to fit is marked
  `truncated`.
- Activity entries `input.requested` and `input.resolved` (with an `outcome`:
  `answered`, `dismissed`, `already_settled`, `not_found` or
  `no_longer_pending`).

Answer with `answer_agent(run_id, input_id, answers={...})`, keyed by field key
(`q0`, `q1`...): an option value or, where `custom` is true, free text for a
`string` field; a list for `multiselect`; `true`/`false` for `boolean`; a
number for `integer`/`number`; `true` to confirm an `external` field once its
URL has been dealt with. Blank answers are left out, and an answer that names
no field is refused because OpenCode would accept it as an empty reply.
OpenCode checks the rest and its reason comes back if it refuses. Or decline
with `answer_agent(run_id, input_id, dismiss=true)`; the agent is told "Nobody
will answer this question. Make reasonable assumptions, state them in your
reply, and continue." unless `message` says otherwise, and carries on.

Each form is settled once. A second answer while one is in flight (from
another client or the dashboard) is refused; a form already settled elsewhere
is dropped from the run and reported with `settled: true`. Answers to
different forms, and permission replies, on the same run are sent one after
another, because each resumes the same turn. `message_agent` and
`switch_agent_model` are refused while a question is pending; `cancel_agent`
still works. OpenCode keeps forms in memory only, so a backend restart loses
them: the run's next poll clears them.

## Results that need a second look

A run can finish as `completed` without delivering what was asked. Its
snapshot then carries `flags`, each with a `code` and a `detail` saying what
to do:

- `empty_reply`: the final turn ended with no text, typically right after a
  compaction. Ask the agent for its report with `message_agent`.
- `handoff_reply`: on a run that has compacted, the final reply is a
  hand-over note (what was done, what is left) instead of the result, the
  pattern of a model that lost the thread after a compaction. Ask it to
  finish and deliver. Without a compaction, the same headings are read as an
  ordinary report.
- `compaction_loop`: three compactions within 60 assistant steps, so each
  freed too little of the context window. Either the first request was already
  large (see [MCP tools of a profile](profiles.md#mcp-tools-of-a-profile)) or a model with
  a small window wrote the summaries (see [Compaction](reliability.md#compaction)).
- `stalled`: a busy run stayed silent after two automatic recoveries (see
  [Frozen streams and failed compactions](reliability.md#frozen-streams-and-failed-compactions)).

The snapshot also counts the root session's `compactions`, the dashboard
shows flags on the run, and `subcontractor wait` exits with `5`.

## Subagents a run starts

An agent can start subagents with OpenCode's `subagent` tool (the v1 `task`
tool); each runs in a child session of the session that called it. The service
discovers child sessions while it polls a run and keeps, for each, its parent,
title (usually the subagent's task description), agent, model and state
(`running`, `completed`, `failed`, `interrupted` or `idle`), plus its tokens
and cost. A snapshot carries `child_sessions` (IDs) and, once any child is
known, `child_status`, a count per state such as `{"completed": 2,
"running": 1}`. The activity log records `child.created` and `child.ended`.
The dashboard shows the whole tree.

`run_agent(subagents=...)` decides whether the run may start subagents, sent to
OpenCode as the root session's own permission rules:

| Value | Effect |
| --- | --- |
| `inherit` (default) | The agent profile's own rules apply; a read-only managed profile may start only `explore` |
| `none` | No subagents: OpenCode removes the tool from the agent's toolset |
| `ask` | Each subagent is a permission request (`needs_permission`, action `subagent`, the subagent's name in `resources`), answered with `respond_agent` |
| `all` | Any subagent, even where the profile forbids them |
| `"explore,general"` | Only the named subagents (a JSON list works too); any other is rejected with "Permission denied: subagent" |

Session rules are evaluated after the agent's, the last match winning. They
govern the run's own agent: a child follows its own profile's rules, so a
general-purpose child allowed by a list may start further subagents of its own
(OpenCode's `explore` may not). `set_agent_subagents(run_id, subagents)`
changes the setting; OpenCode applies it from the agent's next turn, and
subagents already working carry on. After allowing subagents again, say so in
the next message: an agent tends to trust its own earlier finding that it had
no such tool. The setting is kept with the run and shown in snapshots
(`subagents`, when not `inherit`) and on the dashboard.

## Deleting a run

`delete_agent(run_id)` removes a stopped run (`completed`, `failed`,
`cancelled` or `interrupted`) and everything OpenCode kept for it: its root
and child sessions, with their messages, tool output and history, through
OpenCode's own deletion API, and then the run's record in the service
database. It uses the same checks as retention cleanup and goes ahead only
when the session tree is idle, owned by this run alone and has no pending
permission, question or background job. A refused or failed deletion leaves
the record in place and can be repeated. An active run is refused: cancel it
first. A profile reservation the run still held is released. Token and cost
totals per model and minute are not per run and stay in the usage ledger.
Deletion cannot be undone.
