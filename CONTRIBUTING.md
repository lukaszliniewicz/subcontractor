# Contributing

Issues and pull requests are welcome. For anything larger than a fix, please open an
issue first, so that you do not spend time on something I cannot take on.

```bash
uv sync --locked --group dev
uv run ruff check .
uv run ruff format --check .
uv run basedpyright
uv run pytest -q
npx --yes @biomejs/biome@2.6.5 ci src/subcontractor/dashboard_static
```

CI runs these on Linux with Python 3.12 to 3.15, runs the tests on macOS, and audits
the dependencies.

To start the server from the checkout beside an installed one, give it a database and
ports of its own:

```bash
OPENCODE_SUBAGENTS_STATE_PATH=~/.local/state/subcontractor-dev/runs.sqlite3 \
  uv run subcontractor serve --port 8190 --dashboard-port 8195
```

The tests need neither OpenCode nor an account. A few that talk to a real OpenCode are
skipped unless you set the `RUN_LIVE_OPENCODE_...` variable named at their top; use a
throw-away OpenCode setup for them.
