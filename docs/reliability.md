# When something goes wrong

What the service does by itself when it restarts, when a provider fails and when
an agent goes silent, and what is left for you or your agent to do.

## Restarts

Runs are saved in a private SQLite database, by default
`~/.local/state/opencode-subagents/runs.sqlite3`: IDs, title, task, output,
activity and settings, but no credentials. One process at a time may use it; a
second one is refused. The folder must be readable by you alone, and the service
never changes the permissions of an existing folder by itself.

After a restart:

- Finished runs and their output are there as before.
- Runs that were active come back as `interrupted`: the OpenCode server that ran
  them has stopped too. The monitor takes them up again where it can.
  `recover_run` refreshes one by hand, and `message_agent` continues it.
- Runs that waited for a permission or an answer still do. The details return with
  the next look at the run, if OpenCode still has the request. Answer it before you
  send anything else.
- A run whose cancellation was not confirmed keeps its place until it is.

`interrupted` means that nobody has checked the run since. It does not prove that
its work stopped.

## Monitoring

The service looks at every active run each ten seconds
(`OPENCODE_SUBAGENTS_MONITOR_INTERVAL_S`), whether or not a client is waiting for
it, and saves the result when it finishes. States can therefore lag by that
interval. `doctor` says whether the monitor is running.

A passing error of OpenCode's API shows as the run's `warning` and does not fail
the run. The same goes for the first prompt. OpenCode can take over 20 seconds to
open a folder and still accept a prompt whose request timed out, so the run stays
`running` with the warning `initial prompt unconfirmed` until the prompt appears. It
fails with `initial prompt not admitted` only if the prompt never arrived, or if the
session is still empty after two minutes.

## Provider errors

Several builder runs often share one provider deployment and its tokens-per-minute
quota, so a run can meet a `429` that clears within seconds. The service retries
such turns itself instead of ending the run.

An error that waiting cannot fix, such as a used-up quota without a fallback, ends
the run as `failed`. Its `error` carries the provider's message and, if the provider
gives one, the time from which a retry is allowed. To continue sooner, choose
another model with `find_models`, call `switch_agent_model` and send the task again
with `message_agent`.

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
  total. A retry-after longer than 5 minutes is not waited for.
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
  for no fallback). A run switches at most twice in all, counting a switch whose outcome is unknown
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

## Frozen streams and failed compactions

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

## Retention and cleanup

Finished runs are deleted seven days after their last change, together with the
OpenCode sessions they created. The service looks for such runs when it starts and
then about once an hour, up to 20 at a time.

| Setting | Effect |
| --- | --- |
| `OPENCODE_SUBAGENTS_RETENTION_DAYS` | Another number of days; `0` keeps everything |
| `OPENCODE_SUBAGENTS_PRUNE_OPENCODE=0` | Delete only the run's record and leave its sessions in OpenCode |
| `OPENCODE_SUBAGENTS_PRUNE_DRY_RUN=1` | Delete nothing, and list the candidates in the log |

- Only stopped runs are deleted: `completed`, `failed`, `cancelled` with the stop
  confirmed, or `interrupted` and inactive. Runs with pending permissions, background
  jobs or an operation in progress are left for a later pass.
- Before a session goes, the service checks that its whole tree belongs to this run
  alone and is idle. If it cannot tell, it keeps the run. Another process that starts
  work in the same session at that very moment could still be missed.
- It never looks for old sessions of other programs, and never touches your files.
- Deleted sessions leave free space inside OpenCode's database file, which does not
  shrink. Compacting the file is a separate job, to be done by hand with OpenCode
  stopped and a backup at hand.

## Known limitations

- A restart does not preserve a model's answer in progress, only the run around it.
- The service keeps the latest 500 activity entries and one million characters of
  output of a run, and reads the newest 1,000 messages of a session. It is no audit
  log.
- The limit on active runs counts per service. Two services on one machine each
  have their own.
- A run may have up to 512 subagent sessions. Beyond that it reports that it could
  not see them all, and does not claim that a cancellation reached them.
- OpenCode does not always report every subagent or every request in progress.
- Programs that an agent starts and detaches from OpenCode are out of the service's
  sight. They may still be working in a folder after the run has ended.
