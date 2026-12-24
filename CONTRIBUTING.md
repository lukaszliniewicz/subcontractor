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
the dependencies. `uv run subcontractor serve` starts the server from the checkout;
give it a database of its own with `OPENCODE_SUBAGENTS_STATE_PATH` if you also have it
installed.

The tests need neither OpenCode nor an account. A few that talk to a real OpenCode are
skipped unless you set the `RUN_LIVE_OPENCODE_...` variable named at their top; use a
throw-away OpenCode setup for them.
