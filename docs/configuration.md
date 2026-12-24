# Installation and configuration

## Other ways to run it

`subcontractor setup` installs a systemd service for your user. It writes
`~/.config/systemd/user/subcontractor.service`, replaces only a file that it wrote
itself, and never restarts the service while agents are at work. The service starts when
you log in and stops when you log out; after `loginctl enable-linger` it runs from the
start of the computer.

- **Without systemd.** Keep `subcontractor serve` running in a terminal or in a
  service manager of your own, then run `subcontractor setup` beside it: it checks
  the service and chooses a model. This is also the way on macOS.
- **On another port.** `subcontractor setup --port 8190 --dashboard-port 8195`. The
  other commands find the installed service by themselves.
- **Started by the client.** `subcontractor serve --transport stdio` serves the one
  client that starts it, without a dashboard unless you give it a port. A second
  client that does the same is refused, because one process owns the saved runs. Use
  the HTTP address for more than one client.
- **From a checkout.** `uv run subcontractor serve`. A service that runs from a
  checkout should have an environment of its own, apart from the one you develop in.

## Settings

Most of what you may want to change while working is in the dashboard's *Settings* or
in the tools `configure_service` and `configure_models`. The rest are environment
variables. For the installed service, put them into an override:

```bash
systemctl --user edit subcontractor
```

```ini
[Service]
Environment=OPENCODE_SUBAGENTS_ALLOWED_ROOTS=%h/projects
```

They apply after `systemctl --user restart subcontractor`. A restart interrupts runs at
work, so wait until there are none. The ports are the exception: the service gets them
from setup, so change them with `subcontractor setup --port ... --dashboard-port ...`
(`--dashboard-port 0` turns the dashboard off).

They keep the prefix of the project's first name.

| Environment variable | Default | Description |
| --- | --- | --- |
| `OPENCODE_SUBAGENTS_BIN` | `opencode` on PATH or local install | OpenCode binary |
| `OPENCODE_SUBAGENTS_CODEX_BIN` | `codex` on PATH | Codex CLI, used once `configure_service(codex=true)` is set |
| `OPENCODE_SUBAGENTS_MODEL` | `opencode-go/deepseek-v4.1-flash` | Initial default model |
| `OPENCODE_SUBAGENTS_ALLOWED_MODELS` | Discovered from local OpenCode profiles + default | Comma-separated initial allowlist; after first MCP policy change the saved list takes precedence |
| `OPENCODE_SUBAGENTS_MODEL_ACCESS` | `catalogue` | `catalogue` also permits any enabled model from a connected OpenCode provider; `allowlist` permits only the curated list. After the first MCP policy change the saved mode takes precedence |
| `OPENCODE_SUBAGENTS_MODEL_CEILING` | Unset (trusted MCP clients) | Optional, immutable comma-separated host approval ceiling; MCP clients can never add models outside this list |
| `OPENCODE_SUBAGENTS_STATE_PATH` | `~/.local/state/opencode-subagents/runs.sqlite3` | Unique durable DB path |
| `OPENCODE_SUBAGENTS_ALLOWED_ROOTS` | empty | Restrict working-directory selection |
| `OPENCODE_SUBAGENTS_MAX_CONCURRENT_RUNS` | `8` | Maximum active root runs admitted, until changed with `configure_service` or on the dashboard |
| `OPENCODE_SUBAGENTS_MONITOR_INTERVAL_S` | `10` | Seconds between autonomous liveness sweeps; must be positive and finite (recommend >=5 for large workloads) |
| `OPENCODE_SUBAGENTS_RETENTION_DAYS` | `7` | Delete finished runs this many days after their last change, `0` for never; see [Retention](reliability.md#retention-and-cleanup) |
| `OPENCODE_SUBAGENTS_PRUNE_OPENCODE` | `1` | Also delete the owned native OpenCode session tree; set `0` for MCP-only cleanup (may leave OpenCode history behind) |
| `OPENCODE_SUBAGENTS_PRUNE_DRY_RUN` | `0` | Preview eligible MCP run IDs in the log without deleting MCP or OpenCode records |
| `OPENCODE_SUBAGENTS_DEFAULT_WAIT_S` | `42` | Default MCP call wait |
| `OPENCODE_SUBAGENTS_MAX_WAIT_S` | `50` | Maximum requested wait |
| `OPENCODE_SUBAGENTS_MAX_OUTPUT_CHARS` | `60000` | Maximum output returned per call |
| `OPENCODE_SUBAGENTS_SEARCH_DEPTH` | `6` | Default path discovery depth |
| `OPENCODE_SUBAGENTS_SEARCH_LIMIT` | `50` | Default path discovery limit |
| `OPENCODE_SUBAGENTS_SEARCH_MAX_ENTRIES` | `20000` | Maximum directory entries examined per search |
| `OPENCODE_SUBAGENTS_SEARCH_MAX_DURATION_S` | `3.0` | Best-effort wall-clock filesystem traversal budget (seconds) |
| `OPENCODE_SUBAGENTS_DASHBOARD_PORT` | `8095` with `serve`, off with stdio | Loopback port for the operator dashboard, `0` for none; see [The dashboard](dashboard.md) |

The default wait is short because some clients give up on a tool call after a minute.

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

## Safety and access

- **Whoever reaches the service controls it.** The MCP port has no sign-in. It
  listens on `127.0.0.1`, so every user and program on this machine can reach it, and
  nobody else. All clients see and control the same runs. To use it from another
  machine or a hosted client, put a tunnel or proxy that checks who is calling in
  front of it, and never bind it to a public address.
- **An agent works with your rights.** That includes shell commands, which `plan` may
  run too. A [read-only profile](profiles.md) has none, but its `explore` subagent may,
  unless you start the run with `subagents="none"`. `OPENCODE_SUBAGENTS_ALLOWED_ROOTS`,
  a list of folders parted by colons, limits where a run may start. It does not limit
  what its commands can reach. For tasks you do not trust, use a separate account, a
  container or another sandbox.
- **Permissions follow OpenCode's configuration.** When an agent asks, *always* saves
  a lasting rule for that project.
- **Cancelling is checked.** `cancel_agent` stops the run, its subagents and the
  background jobs OpenCode knows of. If a stop cannot be confirmed, the run says
  `cancel_unconfirmed` and keeps its place; call `cancel_agent` again to check.
- **The servers behind it.** OpenCode's server listens on a random local port with a
  password that is kept in memory. It and Codex start without this service's own
  settings in their environment, so agents cannot read them there.

## Upgrading

```bash
uv tool upgrade subcontractor
subcontractor setup
```

Setup refuses to restart the service while runs are active. Clients that stay
connected for long may have to reconnect before they see new tools.

For a service you installed yourself:

1. Wait until `list_runs` shows no active run. A restart interrupts them (see
   [Restarts](reliability.md#restarts)).
2. Stop the service and back up its database (`OPENCODE_SUBAGENTS_STATE_PATH`).
3. Update the code and its environment. Coming from 0.12 or older, also change the
   start command: `python server.py` is now `subcontractor serve`, with the same
   `--transport`, `--host`, `--port` and settings, but over HTTP unless you ask for
   `--transport stdio`.
4. Start it and run `subcontractor doctor`.

Before you go back to an older version, check that it can read what the newer one has
saved, and restore a backup only if it cannot:

- Versions before 0.8 cannot read the [catalogue mode](models.md#limiting-which-models-may-be-used) of
  the model settings. Switch to `allowlist` first.
- Versions before 0.9 ignore a run's own `fallback_models`. Cancel runs that rely on
  `none`.
- Versions before 0.12 drop the MCP choice of profiles they change (see
  [MCP tools of a profile](profiles.md#mcp-tools-of-a-profile)).
