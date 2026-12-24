# Subcontractor

An MCP server that lets an orchestrating agent (Claude Code, a ChatGPT
connector or any other MCP client) hand work to coding agents and supervise
them while it gets on with something else. It drives
[OpenCode](https://opencode.ai) v2, and optionally the
[Codex CLI](#runs-in-codex): the MCP process supervises a loopback-only,
password-protected `opencode serve` instance, and long tasks return a `run_id`
that can be polled, steered or cancelled independently of a single MCP request.

I wrote this for my own workstation, where several orchestrators share one
service, and I'm sharing it as it is. It works for me and I fix what I need;
issues and pull requests are welcome, but I can't promise support or a stable
interface. Settings still carry the `OPENCODE_SUBAGENTS_` prefix from the
project's first name.

## Install

You need Linux with [uv](https://docs.astral.sh/uv/) and
[OpenCode 2](https://opencode.ai/docs). Then:

```bash
uv tool install git+https://github.com/lukaszliniewicz/subcontractor
subcontractor setup
```

`setup` installs a background service for your user, makes sure the default model
can be used (without a sign-in it picks one of OpenCode's free models), sends a
short test prompt and prints the line that connects your client. Run it again after
an upgrade (`uv tool upgrade subcontractor`), or with `--model provider/model` to
change the default model.

- `subcontractor dashboard` opens the dashboard, signed in.
- `subcontractor doctor` says what is wrong, if anything.
- `subcontractor uninstall` removes the service and keeps your saved runs.
- `subcontractor serve` runs the server in the terminal instead. Use it where there
  are no systemd user services, then run `subcontractor setup` beside it to check
  it. A single client can also start its own server with
  `subcontractor serve --transport stdio`; a second one would be refused, because
  one process owns the saved runs.

I use it on Linux. The tests also pass on macOS, where I have not tried it for
real; Windows is not supported.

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

The MCP endpoint supports `streamable-http` and `stdio`. Use OpenCode v2 with the experimental job-list API, verified on 2.3.2.
The initial preferred model is
`opencode-go/deepseek-v4.1-flash`, with
`opencode-go/muse-spark-1.3-contributor` as the first configured fallback.
The MCP has a durable, configurable model allowlist, ordered fallback list,
and per-agent/per-run selection. DeepSeek released V4.1 Flash 1017 on
17 October 2026, but OpenCode Go currently exposes only the unversioned
`deepseek-v4.1-flash` model ID; the MCP **cannot guarantee the exact 1017
checkpoint** through that alias. If a particular checkpoint is essential,
use a provider exposing its versioned ID and add it explicitly to the
allowlist. See the [DeepSeek change log](https://api-docs.deepseek.com/updates/)
and [OpenCode Go model documentation](https://opencode.ai/docs/en/go/).

**Background work and worktree cleanup:** An idle agent turn can still have
OpenCode jobs running or completion notices waiting to be handed off. The run
stays `running` while those jobs or notices remain, with a
`background_jobs_pending` count after inspection. This keeps its concurrency
slot and profile reservation, including for a deliberately long-lived shell.
If the job API cannot be verified, the service withholds a new terminal
outcome; `doctor.background_jobs_api` reports whether it can read that API.
Non-live snapshots and cancellation results still report
`workspace_quiescence: "unverified"`. Processes detached outside OpenCode's
records may still use the worktree; verify separately before removing it.

## Questions from agents (`needs_input`)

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

For recovery without scanning the whole inventory, use
`list_runs(status="interrupted", limit=20)` or another status. A filtered
request without an explicit limit returns up to 50 runs. Pass `next_cursor`
back as `cursor` with the same status filter until it is `null`; the cursor
still works if retention removes the previous page's last run. Calls with no
arguments keep returning the entire inventory. `doctor.recent_failed_runs`
shows the most recently started failed runs still retained, including any
recorded provider error. `doctor.api_ok` checks the OpenCode API; neither
field is a live test of a provider's quota.

### Waiting without repeatedly waking the calling model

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

### Frozen streams and failed compactions

A provider stream sometimes stops sending without closing, leaving a turn
busy for ever. When a busy run shows no progress (no new message, text,
reasoning or tool step) for `stall_minutes` (default 15; set with
`configure_service`, 0 turns it off), and no tool, subagent or background job
is still working, the service interrupts the turn and asks the agent to carry
on, at most twice per run. A run still silent after that is flagged
`stalled`. A turn that fails with `compaction.failed` is retried like a
passing provider error.

OpenCode can also give up a turn without recording that it ended, for example
when its database stays locked while it tries to write the failure. The run
would look busy for ever. When a turn has no recorded end and OpenCode has not
been running it for a minute, the service asks the agent to carry on, within
the same limit of two.

A run is also flagged `stalled` when a prompt is queued, or a background job's
result is due, and OpenCode has run nothing to take it up for `stall_minutes`.
Nothing is sent then: another prompt would only join the queue.

### Results that need a second look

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
  large (see [MCP tools of a profile](#mcp-tools-of-a-profile)) or a model with
  a small window wrote the summaries (see [Compaction](#compaction)).
- `stalled`: a busy run stayed silent after two automatic recoveries (see
  [Frozen streams and failed compactions](#frozen-streams-and-failed-compactions)).

The snapshot also counts the root session's `compactions`, the dashboard
shows flags on the run, and `subcontractor wait` exits with `5`.

## Durable runs and restart semantics

Run metadata is stored in a private SQLite database (default `~/.local/state/opencode-subagents/runs.sqlite3`). Its parent directory must be private (`0700`), and the database must not be accessible by other users (`0600`). Existing shared-directory permissions are never silently changed. Individual corrupt run records are skipped without preventing server startup. Each deployment **must** use its own database via `OPENCODE_SUBAGENTS_STATE_PATH`. A private adjacent `.lock` file uses a process-exclusive advisory lock to reject accidental simultaneous writers (same-process recovery tests are supported). The database stores run and OpenCode session IDs, child IDs, output, activity, and message deduplication state. It does **not** store OpenCode server credentials.

A service restart recovers run IDs, but it **does not guarantee the old OpenCode worker survived**. Runs that were active before the MCP process stopped are restored as `interrupted`, rather than falsely reported as still running. Pending permission IDs are restored as `needs_permission`, and pending question IDs as `needs_input` (without their fields, which return with the next poll if the form still exists); answer them before queuing further work. Use `list_runs`, `recover_run`, and optionally `message_agent(..., delivery="queue")` to continue an interrupted or failed session. Completed runs and their retained output are still available.

Activities are capped at 500 entries per run, and output at one million characters per run. `wait_agent` returns an absolute activity cursor and `activity_gap=true` if older activities were evicted. Each caller owns its cursor; omitting the cursor starts at zero rather than consuming another caller's updates. Results exceeding the per-call output cap show the **latest** text with `truncated=true`; use `get_agent_output` for pages with absolute offsets and `earlier_output_expired` when old output has been evicted. Updated assistant messages are collected incrementally. Transient OpenCode API errors appear in the run's `warning` field rather than irreversibly failing an otherwise healthy run. The same applies to the first prompt: OpenCode can take over 20 seconds to boot a directory's services and still admits a prompt whose request timed out, so a timeout or server error leaves the run `running` with an `initial prompt unconfirmed` warning until the session shows the prompt. A run fails with `initial prompt not admitted;` only when the prompt provably never reached OpenCode, or its session is still idle and empty 120 seconds after launch; resend the task with `message_agent` or start a new run. When a provider rejects a turn with an error that waiting cannot fix (for example an exhausted OpenCode Go quota, `provider.go-limit`), the run ends as `failed` and its `error` carries the provider's message, error type, status and, when the provider supplies one, the UTC time (to the second) after which a retry is allowed. To continue sooner, choose another model with `find_models`, call `switch_agent_model`, and resend with `message_agent`. Short, transient errors are handled by the service itself; see [Recovery from transient provider errors](#recovery-from-transient-provider-errors). A Plan-mode reminder left in the session inbox after such a failure is not treated as pending work. The latest output is retained, not a guaranteed permanent transcript.

## Recovery from transient provider errors

Several builder runs often share one provider deployment and its tokens-per-minute
quota, so a run can meet a `429` that clears within seconds. The service retries
such turns itself instead of ending the run.

- **What is retried.** `provider.rate-limit`, and HTTP 429, 500, 502, 503 and 529
  without a quota type, OpenCode's internal `Failed to execute statement`, and
  `compaction.failed`. Quota, billing, authentication, context-length and other
  4xx errors (`provider.go-limit` among them) are never retried.
- **How.** The run stays `running`. After the wait, the service sends one fixed
  continuation prompt to the same session ("Your previous request stopped on a
  temporary provider error; nothing was rolled back. Continue from where you
  stopped."). The wait is the provider's `retryAfterMs` (counted from the error)
  plus up to 1.5 s of jitter, or, without one, 5, 15, 45, 120 and 120 seconds.
  Runs that hit a rate limit on the same model share one cool-down, so they do
  not all retry in the same second.
- **Limits.** At most 5 retries per failing turn and 10 minutes of waiting in
  total (`_RETRY_MAX_ATTEMPTS`, `_RETRY_TOTAL_WAIT_S` in `controller.py`). A
  retry-after longer than 5 minutes (`_RETRY_MAX_DELAY_S`) is not waited for.
  A retry that succeeds ends the series; a later failure starts a new one.
- **Fallback.** When the retries are used up, the run switches to the first
  model of its fallback chain that has not failed in this run (in any variant)
  and gets the continuation once more. A used-up quota or an unroutable model
  (`provider.go-limit`, quota and billing errors, `provider.no-route`,
  "Endpoint is unavailable") is not waited out: the run switches at once. After
  a used-up quota it skips the provider's other paid models, which share the
  quota, but may use its free ones (a price of zero where other models of that
  provider cost something). After a routing error it skips the whole provider.
  Later switches keep to this. The chain is the model policy's
  `fallback_models` (`configure_models`), or the run's own
  `run_agent(fallback_models=...)` (comma-separated allowed models, or `none`
  for no fallback). A run switches at most twice in all
  (`MAX_FALLBACKS_PER_RUN`), counting a switch whose outcome is unknown
  because OpenCode's answer was lost; snapshots show `fallbacks_used` and any
  `fallback_models` of the run's own. The switch is
  recorded as `model.switched` and `turn.fallback`. Without a usable fallback
  the run ends as `failed` with the provider's reason.
- **Visibility.** `wait_agent` and `list_runs` show the run as `running`.
  `wait_agent` snapshots carry a `retry` object (`kind`, `attempt`, `retry_at`,
  `in_s`, `reason`) while a continuation is pending, and the activity log gets
  `turn.retry` (attempt, delay, reason), `turn.retry_sending`,
  `turn.fallback`, `turn.retry_recovered` and, if the series ends the run,
  `turn.retry_abandoned`. A run that finally fails names every attempt in its
  `error`, for example `retry 1 after 5 s (provider.rate-limit, HTTP 429);
  retries exhausted (5 retries used)`.
- **Dashboard.** A run waiting to retry carries a *retrying* badge, and its
  detail gives the time it resumes.
- **Control.** `cancel_agent` cancels a pending retry. A `message_agent` sent
  during the wait is delivered instead of the continuation (event
  `turn.retry_replaced`), and starts a fresh series.
- **Restarts.** The pending retry is saved with the run. After a restart the run
  is `interrupted` like any other; the liveness monitor, `recover_run` or
  `wait_agent` refreshes it, re-arms the retry and moves it back to `running`.
  The continuation is sent only if the failed turn is still the session's
  latest state, so it is never sent twice.

### Checking the quota first

`check_quota` answers before a run is started. It refuses a model that a run
could not use. For the default model, or the one passed as `model`, `status`
is:

- `available`: the model draws on the OpenCode Go or Codex quota, and there is
  some left.
- `used_up`: it does, and there is none until `available_at`. `alternatives`
  lists the configured fallback models that still work; a run started anyway
  switches to the first of them by itself, unless it was given
  `fallback_models` of its own.
- `not_reported`: a free model, or another provider. OpenCode has no figures
  for these.
- `unknown`: the figures could not be read (`quota_unavailable` says why), or
  the model list could not, so that the model may be a free one.

`quota` shows the allowance for each period (rolling, weekly and monthly for
OpenCode Go), with the share used and the time of the next reset; `quota_of`
names the subscription. Go by `limited` rather than by the percentage: it is
what the subscription itself reports. OpenCode Go's figures are cached for 30
seconds.

OpenCode reads them from its Console, so the service's OpenCode database needs
a sign-in with an OpenCode account that has a Go plan
(`opencode auth login opencode --standalone`, with
`OPENCODE_DB=subcontractor.db` in front if the service has a
[database of its own](#opencodes-database)). A Go API key alone is not enough.
The route is experimental; I verified it on OpenCode 2.6.6.

## Compaction

When a run's history nears its model's context window, OpenCode compacts it:
the compaction agent's model summarises the older history and the run
continues from the summary. OpenCode fits that history into the *compaction*
model's window, not the run's. A compaction model with a smaller window than
the run's model can therefore digest only part of the history each time, and
the run compacts again a few steps later, over and over; each pass costs a
summarising call.

By default this service makes every run compact with its own model, which
always fits its own history. It does so only for the OpenCode server it starts,
through `OPENCODE_CONFIG_CONTENT`, so the OpenCode desktop app and CLI keep
your configured compaction model. `configure_service(compaction_model=...)`
changes this: `session` (the default), `opencode` to keep OpenCode's own
configuration, or an allowed model ID to have that model write every summary.
The setting is saved and applies from the next service restart. A saved model
is checked against the model policy again whenever OpenCode starts: one the
policy no longer allows is not used, runs compact with their own model, and
`compaction_warning` says why.

OpenCode's configuration can set a compaction model but not remove one set
elsewhere, so `session` names a deliberately unresolvable model, for which
OpenCode falls back to the session's own. The service checks every compaction
it sees: run activity records each one with the model that wrote it, and if a
summary was written by another model than the run's, `doctor` and
`configure_service` report it under `compaction_warning`.

## OpenCode's database

OpenCode keeps sessions and provider sign-ins in one SQLite file, by default
`~/.local/share/opencode/opencode.db`. The desktop app, the CLI and this
service's server all use it, and SQLite lets one of them write at a time. On a
large file, another OpenCode server can hold the lock long enough to stop a run
("database is locked" in OpenCode's log).

`configure_service(opencode_database="separate")` gives this service a file of
its own, `subcontractor.db` in the same folder. The default is `shared`. The
setting is saved and applies from the next service restart. Before you change
it:

- The separate file starts without sign-ins. Add the ones your models need
  once, in a terminal:
  `OPENCODE_DB=subcontractor.db opencode auth login --standalone`.
  Providers configured in OpenCode's configuration files need nothing. Later
  sign-ins or account switches in the desktop app do not carry over.
- Runs stay in the file they started in, and each run records which one. After
  a change, earlier runs keep their saved output, but they cannot be continued
  or deleted, and retention leaves them alone, until that file is in use again.
  Snapshots of such runs say so in `session_note`.
- `OPENCODE_DB` in the service's own environment decides the file under either
  setting. Two services on one account that both use `separate` need it, or
  they share `subcontractor.db`.
- Runs saved by a version without this setting name no file and are taken to be
  in `opencode.db`, whatever `OPENCODE_DB` says. If they are elsewhere, they
  stay readable but out of reach.
- A version without this setting ignores runs kept in another file, so rolling
  back hides them but does not harm them.

## Runs in Codex

`configure_service(codex=true)` offers the models of the Codex CLI beside
OpenCode's, as `codex/<model>` with the reasoning effort as the variant
(`codex/gpt-6-luna#low`). It needs the CLI installed and signed in
(`codex login`); runs then use that account and its limits, so the setting is
off by default. `find_models("codex")` lists the models. In `allowlist` mode
they also have to be allowed with `configure_models`.

The service starts `codex app-server` when a run first needs it. Such a run is
waited for, steered, retried, cancelled, continued after a restart, shown on
the dashboard and deleted like any other. The differences:

- `agent` is `plan` or `build`; OpenCode's other profiles do not exist there.
  `plan` runs in Codex's read-only sandbox and never asks. `build` may write in
  its working folder and asks before it does more, which shows as a permission
  request. Codex's own configuration and instructions apply.
- Runs do not get the MCP servers, apps and plugins of your Codex
  configuration. The sandbox does not hold those: a `plan` run could send mail
  with one, or start further runs through this service.
- `subagents` is `none` or the default, and cannot be changed later.
- A run stays where it started: its model can be switched, and falls back, only
  to another of Codex's models.
- Codex cannot put questions to the caller: it is told that there is no answer.
- Messages queued behind a running turn are kept in memory, so a restart of the
  service loses them.
- Codex reports tokens but no costs, so its runs count as costing nothing.

Codex calls the app-server's protocol experimental; I verified this with
version 0.179.0.

## Safety and access

- HTTP binds to `127.0.0.1` by default. To reach it from another machine or a hosted client, put an authenticating tunnel or reverse proxy in front of it rather than binding MCP directly to a public interface: the MCP port itself has no authentication.
- `OPENCODE_SUBAGENTS_ALLOWED_ROOTS` is a colon-separated list of allowed working-directory roots. When unset it allows any local directory readable by the user. The path restriction applies to **MCP workdir selection**, not to all subprocess filesystem access. It is **not a security sandbox**.
- Run under a dedicated OS account, filesystem sandbox, or container for genuinely untrusted tasks. **Every MCP client connected to the same service shares the same run inventory and control authority**, including cancelling or messaging another client's runs. The service is single-trusted-operator, not tenant-isolated; a descriptive run label is not an access-control mechanism.
- Explicit `respond_agent` permission requests should be considered carefully. `always` may change persistent permissions for subsequent operations.
- `cancel_agent` checks the job list as well as foreground sessions and inboxes.
  It uses the native job cancel route when available. On OpenCode 2.3.2 it can
  stop a verified shell by its OpenCode handle; that operation also removes
  the native shell's retained output. Jobs whose ownership or stop cannot be
  confirmed leave the run `cancel_unconfirmed`, with its slot reserved.
  Retry `cancel_agent(run_id)` to recheck the backend.
- The daemon stores a password in memory, uses password authentication, and listens on an ephemeral loopback port.
- `opencode serve` and `codex app-server`, and so every agent, start without any `OPENCODE_SUBAGENTS_*` variable: agents cannot read this service's state path, allowlist or limits from their environment.

## Configuration

| Environment variable | Default | Description |
| --- | --- | --- |
| `OPENCODE_SUBAGENTS_BIN` | `opencode` on PATH or local install | OpenCode binary |
| `OPENCODE_SUBAGENTS_CODEX_BIN` | `codex` on PATH | Codex CLI, used once `configure_service(codex=true)` is set |
| `OPENCODE_SUBAGENTS_MODEL` | `opencode-go/deepseek-v4.1-flash` | Initial preferred model; the OpenCode Go alias does not expose its exact checkpoint |
| `OPENCODE_SUBAGENTS_ALLOWED_MODELS` | Discovered from local OpenCode profiles + default | Comma-separated initial allowlist; after first MCP policy change the saved list takes precedence |
| `OPENCODE_SUBAGENTS_MODEL_ACCESS` | `catalogue` | `catalogue` also permits any enabled model from a connected OpenCode provider; `allowlist` permits only the curated list. After the first MCP policy change the saved mode takes precedence |
| `OPENCODE_SUBAGENTS_MODEL_CEILING` | Unset (trusted MCP clients) | Optional, immutable comma-separated host approval ceiling; MCP clients can never add models outside this list |
| `OPENCODE_SUBAGENTS_STATE_PATH` | `~/.local/state/opencode-subagents/runs.sqlite3` | Unique durable DB path |
| `OPENCODE_SUBAGENTS_ALLOWED_ROOTS` | empty | Restrict working-directory selection |
| `OPENCODE_SUBAGENTS_MAX_CONCURRENT_RUNS` | `8` | Maximum active root runs admitted, until changed with `configure_service` or on the dashboard |
| `OPENCODE_SUBAGENTS_MONITOR_INTERVAL_S` | `10` | Seconds between autonomous liveness sweeps; must be positive and finite (recommend >=5 for large workloads) |
| `OPENCODE_SUBAGENTS_RETENTION_DAYS` | `7` | Prune eligible inactive runs this many days after their last saved update; set `0` to disable all retention |
| `OPENCODE_SUBAGENTS_PRUNE_OPENCODE` | `1` | Also delete the owned native OpenCode session tree; set `0` for MCP-only cleanup (may leave OpenCode history behind) |
| `OPENCODE_SUBAGENTS_PRUNE_DRY_RUN` | `0` | Preview eligible MCP run IDs in the log without deleting MCP or OpenCode records |
| `OPENCODE_SUBAGENTS_DEFAULT_WAIT_S` | `42` | Default MCP call wait |
| `OPENCODE_SUBAGENTS_MAX_WAIT_S` | `50` | Maximum requested wait |
| `OPENCODE_SUBAGENTS_MAX_OUTPUT_CHARS` | `60000` | Maximum output returned per call |
| `OPENCODE_SUBAGENTS_SEARCH_DEPTH` | `6` | Default path discovery depth |
| `OPENCODE_SUBAGENTS_SEARCH_LIMIT` | `50` | Default path discovery limit |
| `OPENCODE_SUBAGENTS_SEARCH_MAX_ENTRIES` | `20000` | Maximum directory entries examined per search |
| `OPENCODE_SUBAGENTS_SEARCH_MAX_DURATION_S` | `3.0` | Best-effort wall-clock filesystem traversal budget (seconds) |
| `OPENCODE_SUBAGENTS_DASHBOARD_PORT` | `8095` with `serve`, off with stdio | Loopback port for the operator dashboard, `0` for none; see below |

The default wait is capped to protect clients with short custom-tool timeouts. Startup work is subtracted from the requested wait window, although HTTP calls and final status polling can still incur some additional latency.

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

## Operator dashboard

A web dashboard shows every run as it happens, grouped into *Needs attention*,
*Running* and *Finished*. A run is listed under its title (`run_agent`'s `title`,
or else the first line of the task). Open one to see its task, its questions and
permission requests, its result, the subagents it started and its activity.
Once a run has finished, *Result* is its final reply; *Show everything it wrote*
adds what came before. Replies are drawn from their Markdown; links stay text.
Viewing reads the controller's memory only and never contacts OpenCode, except
when you open a subagent (its latest report and recent tool calls) or need the
list of models.

It can also act on a run, through the same code paths and profile-use fencing
as the MCP tools:

- **Message** the agent: *Queue* waits for the current turn, *Steer* joins the
  turn in progress, *Interrupt* stops it and sends the message as the next
  turn (the same as `message_agent`).
- **Answer a permission request**: *Allow once*, *Always allow* (asks for a
  second click, and saves the request's listed patterns as standing rules for
  the project) or *Reject* (the same as `respond_agent`). After a service
  restart only a request's ID and tool name are kept until the run is polled
  again, so the dashboard offers only *Reject* until the full request is back.
- **Answer a question**: each pending form is shown as a form, with option
  lists, free text where the agent allows its own answer, and *Send answer*,
  or *Dismiss* (a second click confirms) to tell the agent to assume and carry
  on (the same as `answer_agent`). A sign-in or other step that an MCP server
  hands over as a URL is shown as text with a copy button and never opened by
  the dashboard; tick *Done* once it is finished. Questions keep the order in
  which they appeared, and their buttons pause briefly whenever one appears or
  moves, as permission requests do.
- **Cancel** a run, with a second click to confirm (`cancel_agent`).
- **Switch model** for the next turn, among the allowed models
  (`switch_agent_model`).
- **Subagents**: allow, forbid or ask for each subagent from the next turn
  (`set_agent_subagents`). A list of names set through the MCP tool is shown
  but not edited here.
- **Delete** a stopped run, with a second click to confirm (`delete_agent`).

*Settings* changes two things for the whole service. Both are saved in the
run-state database and outlast restarts:

- **Default model**, with its reasoning effort, for new runs that name none
  (`configure_models`). It joins the list of allowed models if it is not on it
  yet. Fallbacks stay as they are, except that the default cannot be one too.
- **Runs at once** (`configure_service`), replacing the configured limit.
  Lowering it stops no run; new launches are refused until enough finish.

If OpenCode runs the `question` tool but reports no form for it (an older
OpenCode), the dashboard falls back to flagging the question and offering
*Reply with interrupt*, which stops the question and sends your answer as the
next instruction. Every control is logged at INFO level with the action and
run ID, never the message or answer text.

### Token use and cost

The dashboard shows how many tokens runs use and, where a provider reports one,
what they cost. The figures come from OpenCode itself: every session object
(`GET /api/session/{id}`, and each child in the session listing) carries running
totals as `tokens` (`input`, `output`, `reasoning`, `cache.read`, `cache.write`)
and `cost`. The controller reads them on each poll it already makes, so there
are no extra requests, and nothing is read from OpenCode's database.

- **Per run.** New tokens (input, output and reasoning), cached tokens and
  the cost are at the foot of a run, under *IDs, settings and use*. A run's total
  covers its whole session tree, children included. It is kept with the run and
  survives a restart.
- **Per model.** The button with the tokens of the last hour opens a table. It
  shows, for each model, the tokens a minute now, the busiest minute of the last hour, a bar per minute for
  the last hour, and the totals for the last hour and the last 24 hours. A run
  that shares a deployment's quota with others can be seen approaching its
  tokens-per-minute limit here. The change in each session's totals between
  two polls is added to the model's total for that minute (the model comes from
  the session, so a switch of model is attributed correctly). The per-minute
  totals are kept for two days in the state database (table `usage_minute`) and
  survive restarts.
- **Cache.** Cached tokens are listed apart from new ones. A provider may count
  cache reads towards a tokens-per-minute quota, so the busiest minute is also
  given with the cache included; which figure a given provider enforces is not
  something OpenCode reports.
- **Cost.** OpenCode computes `cost` from the price table it holds for the model,
  so it is an estimate, not an invoice. Azure Foundry deployments report one;
  OpenCode Go and the free models report 0. A zero beside real token counts is
  shown as *not reported* and never as free. If only some of the tokens in a
  total came with a cost, the total reads `≥` and the tooltip says so.
- **Limits.** Totals start when this version first polls a run: a run that was
  already going, or a session found long after its creation, only sets a
  baseline, so its past use shows in that run's own total but not in the
  per-minute history. Tokens are attributed to the minute of the poll that saw
  them, which is at most one monitor interval (10 s by default) late. A
  session read by an OpenCode that reports no token figures counts as
  unavailable, not zero.

It is on by default at port 8095 (`--dashboard-port`, or
`OPENCODE_SUBAGENTS_DASHBOARD_PORT`; `0` turns it off). It listens on its own port, never on the MCP
port that tunnels and clients use, on both loopback addresses (`127.0.0.1` and,
where available, `::1`), and is served only as `http://subagents.localhost:PORT/`
so that its cookie is not sent to other local web servers; `127.0.0.1:PORT` and
`localhost:PORT` redirect there. The cookie is named after the port, so the
dashboards of two deployments do not sign each other out. If the port is
invalid or either loopback address is already taken, the MCP server logs the
error and carries on without the dashboard.

The quickest way in is `subcontractor dashboard`, or to ask the agent you work
with to open the dashboard: the `open_dashboard` tool returns a fresh single-use
login link to click. The
service also writes the current link to `dashboard.url` beside the run-state
database (by default `~/.local/state/opencode-subagents/dashboard.url`).
Paste it into the browser, or:

```bash
xdg-open "$(cat ~/.local/state/opencode-subagents/dashboard.url)"
```

Opening the link signs the browser in with a random HttpOnly session cookie
and immediately replaces the link with a fresh one, so a link that leaks into
shell history, process listings or browser history is already spent. The
browser stays signed in for 30 days, also across restarts:
`runs.sqlite3.sign-ins.json`, beside the run-state database and named after it,
holds digests of the session cookies, from which no cookie can be made. To sign
every browser out, stop the service, delete that file and start the service
again. With the `stdio` transport, sign-ins end with the server. The link file
is deleted when the service stops or cannot bind its port.

Protections, since any web page in your browser can send requests to
localhost:

- every request must carry a `Host` of `subagents.localhost` with this port,
  which defeats DNS rebinding;
- API requests marked `Sec-Fetch-Site: cross-site` are refused, any non-GET
  request needs a matching `Origin`, and WebSocket upgrades are refused;
- controls accept only `application/json` bodies of at most 512 KiB, which no
  cross-site form or simple request can send;
- a strict Content Security Policy allows only the dashboard's own scripts and
  styles and forbids framing; responses are `no-store` and send no referrer;
- run content is rendered as text, never as HTML, and permission requests are
  shown in full, with control, bidirectional and other invisible characters
  and long runs of blank space made visible; requests keep the order they
  arrived in, and their buttons ignore clicks for a moment whenever one
  appears or moves.

Browsers send a cookie to every port of a host, so another program listening
on some other port of `subagents.localhost` could receive the session cookie
if a web page sent the browser there. That needs a hostile local process,
which could already drive every run through the unauthenticated MCP port, so
the dashboard adds no new exposure; it would matter once the MCP port itself
requires authentication.

Keyboard: `/` focuses the filter, `j`/`k` move between runs, `Esc` clears the
selection, and `Ctrl`+`Enter` sends a message from the message box.

## Development

```bash
uv sync --locked --group dev
uv run ruff check .
uv run ruff format --check .
uv run basedpyright
uv run pytest -q
npx --yes @biomejs/biome@2.6.5 ci src/subcontractor/dashboard_static
uv export --locked --no-dev --no-emit-project --format requirements-txt -o /tmp/subagents-runtime.txt
uv run pip-audit -r /tmp/subagents-runtime.txt --disable-pip --progress-spinner off
```

Run a checkout with `uv run subcontractor serve`. The supported minimum is Python 3.12; CI checks Python 3.12, 3.13, 3.14 and 3.15 for formatting, lint, strict typing, tests and dependency auditing. Python 3.15.2 has also passed isolated native OpenCode integration tests. CI pins uv 0.13.7 so that its Python 3.15 installation uses a stable build rather than an older beta.

If the service runs from a checkout, give it its own installed environment
and keep test and development syncs apart from it, for example by setting
`UV_PROJECT_ENVIRONMENT` to a fresh scratch directory for the commands above.

## Upgrading a running service

A restart stops the OpenCode backend, so runs in flight come back as
`interrupted` until the liveness monitor or `recover_run` resumes them (see
[Durable runs and restart semantics](#durable-runs-and-restart-semantics)).
Waiting calls return at once, and connections still open after three seconds
are closed, so a stop takes a few seconds.

1. Run the checks above on the new version.
2. Wait until `list_runs` shows no active run, or ask the orchestrators that
   use the service to hold off.
3. Stop the service, back up the run-state database
   (`OPENCODE_SUBAGENTS_STATE_PATH`), update the checkout and its environment,
   and start it again. Coming from 0.12 or older, also change its start command:
   `python server.py` is now `subcontractor serve`, with the same `--transport`,
   `--host`, `--port` and environment settings, but HTTP unless you ask for
   `--transport stdio`.
4. Check that `doctor` reports `api_ok`, and run a small agent task.
5. Reconnect long-lived MCP clients (ChatGPT connectors, Claude Code
   sessions) when an upgrade adds or changes tools: they cache the tool list.

Before a rollback, check that the saved state and model policy suit the older
version (in particular [catalogue mode](#model-selection-failover-and-reusable-profiles)),
and restore a backup only when necessary, keeping newer state aside.
Versions before 0.9.0 do not know a run's own `fallback_models`: they ignore
it, and drop it when they save the run, so after a rollback past 0.9.0 such
runs follow the service's fallback chain. Cancel runs that rely on
`fallback_models="none"` before rolling back.

## Model selection, failover and reusable profiles

New runs choose models in this order:

1. The optional `run_agent(model="provider/model")` override.
2. The requested primary agent profile's explicit model.
3. The persisted default model in `list_models`.

In the default `catalogue` access mode, the model may be any enabled model
that OpenCode reports for a connected provider (its `/api/model` route only
lists providers with working configuration), plus anything on the curated
allowlist. A `#variant` suffix must be one the model advertises. Set
`model_access="allowlist"` to restrict launches to the curated list; an
allowlisted base model also approves the variants OpenCode advertises for it,
so `provider/model` covers `provider/model#max`. A host ceiling, when
configured, still applies in both modes; a ceiling entry for a base model also
approves its variants. The curated allowlist remains the home
of the default and fallback models. A policy saved by an earlier release stays
allowlist-only (with a `warning`) until a client opts in with
`configure_models(model_access="catalogue")`. Saving catalogue mode writes
policy schema v2, which releases before 0.8 cannot read; switch back to
`allowlist` before rolling back. The catalogue is the global OpenCode view:
providers configured only in a project's `opencode.json` are not yet visible.

Use `find_models(query, provider="", limit=10)` to turn a name into an
exact ID. Every word of the query must appear in the ID, display name or
family; results are ranked and include display name, USD price per million
tokens (0 can mean subscription-billed or self-hosted, not free), context
and output limits, tool support, input modalities, reasoning variants, and
whether the model is `allowed` (launchable now) and `allowlisted`. With no
match, `did_you_mean` suggests close IDs. Provider settings and headers are
never returned. Choosing a different model can change cost considerably.

`list_models` reports the policy, its monotonic revision, per-provider
model counts and `catalogue_count`. Pass `include_available=true` (optionally narrowed by
`provider` or a substring `query`, and `detail=true` for metadata) to list
catalogue IDs, capped at 200.
`configure_models(add_models=[...], remove_models=[...])` edits the curated
list in place; `configure_models(allowed_models=[...], default_model="...",
fallback_models=["opencode-go/muse-spark-1.3-contributor"],
expected_revision=N)`
saves a change in this deployment's **private SQLite state**; concurrent
orchestrators should send the revision they previously read to avoid
accidentally replacing another client's policy. Either argument may be
omitted to preserve that part. The first allowed `fallback_models` entry is
the model a run switches to when its provider keeps failing with transient
errors (see [Recovery from transient provider errors](#recovery-from-transient-provider-errors));
an orchestrator can also choose a different model explicitly at any time.
No model is switched automatically for any other reason, because the original
run may still be active.
If the preferred model changes, the previous default becomes the first
alternative unless the operator explicitly supplies a new fallback list.
The new policy affects **future selections**, not the model of
already-running sessions. For a hard organisational
ceiling, operators can set `OPENCODE_SUBAGENTS_MODEL_CEILING` in the
service environment. All connected MCP clients currently have equal
administrative rights; this is a **single-trusted-operator deployment**, not
a multi-tenant authorisation system. Configure a ceiling before offering
this MCP to untrusted clients.

`switch_agent_model(run_id, model)` uses the verified native OpenCode v2
`POST /api/session/{id}/model` route. It updates the existing session's
model for future provider turns. **It neither interrupts nor automatically
replays the current turn.** If the previous provider hangs, call
`message_agent(..., delivery="interrupt")` to replace the stuck turn after
switching, or cancel the old run and use `run_agent(model=...)` to start
fresh. Treat `cancel_unconfirmed` as unresolved; do not assume the old
agent has stopped. Changing a model can change cost and output behaviour.

OpenCode itself stores reusable agent profiles as Markdown under
`~/.config/opencode/agent/*.md`. Existing profiles, created outside this MCP,
remain **read-only from
the MCP management interface**. All profiles may be listed with
`list_agents`; the response distinguishes `configured_model` from
`effective_model`, and flags disallowed/unlaunchable entries.

The profile management tools create only `mcp-<slug>.md` files, with
revision and SHA-256 ownership tracking in a private manifest
`~/.config/opencode/agent/.subagents-managed-profiles.json`. Deployments
that share the profile directory serialise changes through an advisory lock
file. The
default `create_profile` is a **primary read-only profile**: it can read and
search files and the web, ask questions and start OpenCode's `explore`
subagent, and everything else is denied. A general-purpose subagent could edit
files on its behalf. OpenCode's own rules let `explore` run shell commands; deny
`shell` for that agent in OpenCode's configuration if it must not.
Runs of read-only profiles written before this rule existed get the same
limit at launch unless `subagents` is set explicitly. Setting `read_only=false` explicitly lets the
profile use the normal OpenCode permissions for implementation tasks; it
does not grant permissions forbidden by the host. Instructions,
description, an optional model and step limit are reusable. An omitted
profile model inherits the MCP default at launch. Existing native files,
external edits, symlinks and stale revisions are never overwritten or
deleted. The native `list_agents(path="/path/to/project")` view includes
project-local agents and their model overrides; `run_agent` honours those
overrides instead of assuming the global profile is authoritative.
Call `get_profile` to obtain the current revision before
`update_profile`, or `delete_profile(..., confirm=true)` to remove it.
Deletion is blocked while that deployment has an active run using the
profile. OpenCode watches profile files and normally reloads additions,
updates and deletions without a restart. Changes to the globally shared
profile directory can affect **every deployment that shares it** and are not
currently scoped by an individual orchestrator or tenant.

#### MCP tools of a profile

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

For code work, prefer `plan` to investigate and `build` to implement.
Use separate Git worktrees for concurrent writers to the same repository,
run local checks and have an independent agent review consequential changes
before pushing. Use `wait_agent` and the returned activity cursor for
progress; background monitoring continues after an MCP client disconnects.

### Profile crash recovery and cross-deployment coordination

Set `OPENCODE_SUBAGENTS_PROFILE_MUTATIONS_ENABLED=0` on the first
deployment of a rolling upgrade to disable create/update/delete while the
other process still uses the older code. The flag is reported by `doctor`.
When both services are on the new version and active work is reconciled,
set it back to `1`. Read-only inspection and safe lease reconciliation
remain available with profile mutations disabled.

Profile changes use a private, **write-ahead transaction journal**, followed
by a durable Markdown change, manifest replacement, and mirror update. A
process killed between any of those steps leaves a recoverable journal,
which is replayed on the next profile operation. Recovery accepts only the
previous or intended file contents and refuses unexpected external edits.
If the manifest is corrupted, the last committed mirror may restore it,
preserving a private forensic copy of the damaged file; a missing, invalid
or stale backup is repaired from an intact authoritative manifest.
A future unknown schema is never silently downgraded. Legal Unicode
instructions cannot exceed the journal recovery decoder's capacity.
If both copies are damaged or the journal is malformed, all profile
mutations **fail closed** until an operator repairs the records. The journal and mirror
are in the same global agent directory as the managed files and have
private file permissions. Unmanaged native profiles are never adopted.

A second private SQLite registry, `.subagents-profile-uses.sqlite3`, stores
**durable profile-use reservations**, created *before* OpenCode session
creation. Every deployment on the host uses the same registry and
serialise their writes, updates and profile deletion through the shared
manifest lock. When one deployment starts or resumes a managed profile,
the other deployment cannot update or delete it. The reservation is
released only after a confirmed terminal run is durably persisted; a new
turn on the same session acquires another reservation before dispatch.
A crashed MCP process leaves its reservation in place even if the PID
disappears, since a native OpenCode session can continue independently.

`list_profile_uses(name="")` displays these reservations.
`reconcile_profile_uses(name="")` removes **only** those whose exact
run/session/profile IDs match a saved, confirmed `completed` or `cancelled`
run in its original private SQLite state database. Missing native session
IDs, uncertain session-creation results, still-running/interrupted runs,
and unverified failures are deliberately not discarded. An abandoned reservation whose native session remains unverified can
be released **only through an emergency administrative override**.
`administrative_release_profile_use` is disabled unless the host explicitly
sets `OPENCODE_SUBAGENTS_ALLOW_FORCED_PROFILE_RELEASE=1`. It requires
an exact reservation token/profile/session match, a named reviewer, a
substantive reason, `verified_native_idle=true`, `confirm=true`, and
confirmation the original MCP process is no longer running. The action
writes a durable, transactional SQLite audit record before releasing
the reservation. `list_profile_release_audit` exposes that trail.
It does **not** prove cross-process OpenCode liveness by itself; the
reviewer must independently check any root and child sessions, since
native OpenCode work can outlive the original MCP process. Ordinary users
should rely on `reconcile_profile_uses`, not the emergency override.

If `POST /api/session` fails before any connection is established, no
native session could have been created, and the reservation is now
released automatically. Ambiguous server responses, initial-prompt
failures, and interrupted work still remain protected until verified.

Managed-profile bind and terminal release calls execute in worker
threads, so a second deployment's shared `flock` cannot stall the
entire MCP event loop. Lock acquisition has a six-second deadline instead
of waiting indefinitely. Releases are tracked and drained on service
shutdown; even a cancelled initiating MCP call cannot cancel an already
scheduled unused-reservation cleanup. SQLite-only release, inspection and
reconciliation remain available if the Markdown ownership manifest
is damaged. A background release failure leaves its durable row for
safe reconciliation.

**Fresh-turn completion fence:** when an existing session receives another
prompt, the controller retains its reservation until the submission is
acknowledged and its own turn is confirmed idle. OpenCode v2 normally
returns the accepted **user message ID** from the prompt endpoint. The
controller matches that exact ID in subsequent native messages, then
requires an idle event newer than the actual user-message timestamp.
This also handles queued prompts whose message is not written until
later than the HTTP acknowledgement. Alternative admission responses
without a user-message ID use the documented timestamp-based fallback.
A status poll overlapping the HTTP POST cannot certify completion before
acknowledgement, and a stale idle/outcome from an earlier turn cannot
release the profile. The fence is persisted across MCP restarts;
confirmed cancellation may still release it. A permission response
similarly requires a new idle before terminal release. Missing or
ambiguous completion evidence retains the reservation for investigation
rather than guessing that a session has stopped.

**Failed resumed commands and permission grants:** if submitting a new
prompt fails before the HTTP connection is established, the controller
restores the previous completion state and releases the unused reservation
when that earlier turn was already terminal. If a POST returns an ambiguous
error, such as a gateway failure after it might have accepted the prompt,
the reservation stays protected. Its status includes a warning, and the
controller may only recognise eventual completion from user and idle
events newer than the locally recorded submission time; otherwise the
reservation requires investigation and, exceptionally, audited manual
recovery. A permission response has a separate millisecond timestamp
boundary set before the reply POST. An earlier, previously unseen idle
message cannot be mistaken for completion of the resumed turn. Failed
permission-reply submissions follow the same safety rule: a definitive
pre-connection failure restores the previous permission/fence state, while
an ambiguous backend error or a cancelled client call preserves the
reservation and records a warning. A fresh native idle event after the
reply attempt can confirm subsequent completion; an old idle cannot.

A disposable live OpenCode probe confirmed that the prompt endpoint
returns a native user-message object with `id` and `time.created`.
The exact ID also appeared in the subsequent session-message list, both
for an idle-session prompt and for a prompt queued during active work.
Native message timestamps use epoch milliseconds; some alternative
admission responses may instead provide `timeCreated`. Tests exercise
both response forms, native message-ID reconciliation, definitive and
ambiguous network errors, and stale permission events. No missing
completion evidence is guessed or fabricated.

The core native integration tests run in disposable processes. An
additional opt-in native resume test requires a separately authenticated
**disposable** OpenCode environment and is gated by
`RUN_LIVE_OPENCODE_RESUME=1`; it is not run by the ordinary
`RUN_LIVE_OPENCODE_MODELS` setting. Account credentials are never copied
automatically into test fixtures.

**Rolling-upgrade constraint:** this protocol protects cooperating
deployments running the updated version. Older processes do not create
reservations, so do not enable profile mutation until every deployment
on the host has been updated, its active work drained and its existing
run state checked. The registry is host-local, not a
distributed multi-host coordination service. It is not an authorisation
boundary between untrusted MCP clients.

## Autonomous run monitoring and recovery

The MCP service owns a periodic background monitor for runs in `running`,
`needs_permission` or `needs_input`, including tasks launched with `wait_s=0`. Clients are not
required to keep calling `wait_agent` for a finished session to become
`completed` (or `failed`) and have the result persisted to SQLite. The
monitor is tied to the MCP server lifespan across stateless HTTP and stdio,
uses at most three concurrent status refreshes, and does not interrupt agents.
It uses periodic reconciliation, **not a live OpenCode event subscription**,
so displayed states can lag actual completion by the configured interval
plus the time required to sweep active roots. `doctor` reports whether
monitoring is running and the configured interval.

During startup, saved `running` records are marked `interrupted` in memory
**and the corrected phase is immediately saved to SQLite**, even if no client
ever asks for that run. `interrupted` means the previous controller's status
is no longer verified; it does not prove an orphaned backend session cannot
exist. Runs with unresolved cancellation remain `cancel_unconfirmed` and
retain a concurrency slot until their stop is confirmed. A service upgrade
will not rewrite an already-running installation's database until that
installation is restarted; do not restart a busy service just to clean up
dashboard counts.

## Time-based retention and OpenCode cleanup

The retention cleaner is opt-out and runs separately from the liveness monitor:
it performs a small batch (up to 20 runs) at startup and then approximately
hourly. The default is **seven days after the last SQLite state update**, not
seven days after launch. Set `OPENCODE_SUBAGENTS_RETENTION_DAYS=0` to disable
both MCP and OpenCode pruning. For a preview before enabling destructive
cleanup, set `OPENCODE_SUBAGENTS_PRUNE_DRY_RUN=1` and inspect the service log;
the preview lists candidate IDs, not a guarantee that all their native sessions
are inactive.

Only `completed`, `failed`, confirmed `cancelled`, or suitably inactive
`interrupted` runs are eligible. Unconfirmed cancellations, active work, pending
permissions, in-flight control operations, and ongoing status polling are
protected. A `cancelled` run may still have its `cancel_requested` flag set:
the confirmed terminal state is what makes that record eligible.
Both MCP-only and native cleanup check the current job list against the owned
session tree. Jobs, undelivered notices, or an unavailable job API retain the
record for a later sweep.

By default the cleaner **also deletes the exact root and child sessions created
by this MCP from OpenCode's own database**, using the native OpenCode v2 endpoint
`DELETE /api/session/{id}`. Before deletion it discovers the bounded complete
session tree, checks ownership against all other known MCP roots, confirms that
none of those sessions are busy, and checks OpenCode inboxes and permissions.
A missing or malformed API response fails closed. The native active-session
endpoint is process-scoped, so the cleaner also checks persisted busy/idle
timestamps, refusing to delete any session still marked busy. It refuses
cross-project child sessions and mismatched parentage. This reduces but cannot
eliminate a race with another process starting work at the same moment; test
with `OPENCODE_SUBAGENTS_PRUNE_DRY_RUN=1` before enabling the policy on
multi-process installations. A deletion failure or unconfirmed native session
removal retains the MCP record for a later attempt.
Any newly discovered child IDs are verified and saved in MCP SQLite before
native deletion, so they remain recoverable even after a partial failure. This
retention-only lineage update preserves the original ageing timestamp rather
than restarting the seven-day period. Successful native deletion can therefore
remove the MCP record in the same sweep.

**Scope:** this never scans OpenCode's entire database for unrelated old
sessions, and it does not touch any workspace/source files. OpenCode is shared
with other tools. An isolated native OpenCode 2.2.5 test verified deletion of a
root and child while preserving an unrelated session. The SDK's older
`DELETE /session/{id}` path returned HTTP 405 on the OpenCode version tested and must
not be used here.

**Disk-space limitation:** session deletion lets SQLite reuse freed pages, but
the shared `opencode.db` file need not shrink immediately. A busy
OpenCode database can grow to many gigabytes with `auto_vacuum=0`.
Never run `VACUUM`, rewrite shared tables, or force a database restart as part
of automatic pruning. Physical compaction would be a separate, explicitly
scheduled maintenance task with sufficient free space and a backup. The native
v2 cleanup also does **not** remove historical OpenCode v1 `session`, `message`
and `part` tables; those belong to a separate migration/maintenance decision.

## Known limitations

Persistence protects run metadata, not an arbitrary in-progress model inference across process death. The OpenCode backend may not always expose every child or preserve every in-flight request. Message polling considers the newest 1000 messages per session and retains a bounded output window; the MCP is not a full audit-log replacement. The concurrent-run cap is per MCP process, not a machine-wide limit if multiple deployment instances are running. SQLite snapshots are currently written synchronously, which may become a latency concern with very large transcripts or many concurrent runs. Polling of the *same* run is coalesced across simultaneous waiters; each client still owns its own activity cursor. Admission refreshes a bounded sample of cached active runs before returning a full-capacity error; it also retries earlier unconfirmed cancellations conservatively, while retaining their slots unless stopped. Child-session discovery uses bounded cursor pagination and an explicit initial 51-entry request on the installed OpenCode v2 API. It caches a complete child graph briefly (2 seconds), caches child permission and question-form checks for up to 1.5 seconds, and permits eight children to be checked concurrently. The 512-session per-run discovery cap is an operational safety limit: if exceeded, the run reports incomplete discovery and does not claim a safe complete cancellation. MCP wait calls bound each backend refresh even if the backend is slow. A server restart does not preserve active model inference. Restrict destructive privileges through the OpenCode agent configuration or OS isolation.
