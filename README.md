# Subcontractor

Subcontractor lets the coding agent you work with hand jobs to other agents. Your
agent, be it Claude Code, Codex or anything else that speaks MCP, says what needs
doing. Subcontractor runs it in the background with [OpenCode](https://opencode.ai)
and the model you choose, and you follow along in a dashboard.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
  <img src="docs/images/dashboard-light.png" alt="The dashboard: one run asks a question, one is at work and three have finished. The result of one of them is open.">
</picture>

- **Keep your main model for the thinking.** Research, tests and routine changes can
  go to a cheaper model, or a free one.
- **Do several things at once.** Runs work side by side and carry on when your agent
  is busy or its session has ended.
- **Stay in charge.** An agent can ask you a question or for a permission. You can
  steer it, stop it, or pick up where it left off a day later.

## Getting started

You need Linux, [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[OpenCode 2](https://opencode.ai/docs). If you don't have OpenCode yet:

```bash
curl -fsSL https://opencode.ai/v2/install | bash
```

**1. Install Subcontractor and set it up.**

```bash
uv tool install git+https://github.com/lukaszliniewicz/subcontractor
subcontractor setup
```

Setup installs a background service for your user, makes sure that a model can be
used, and tries it with one short prompt. You don't need an account: without one, it
picks a [free model](#models-and-your-data), which has a daily limit.

**2. Connect your agent.** Setup prints the line for this. For Claude Code:

```bash
claude mcp add --transport http --scope user subcontractor http://127.0.0.1:8090/mcp
```

For Codex:

```bash
codex mcp add subcontractor --url http://127.0.0.1:8090/mcp
```

Any other client takes the address `http://127.0.0.1:8090/mcp` (streamable HTTP, no
sign-in). Start a new session of your agent afterwards, so that it sees the tools.

**3. Hand something over.** Open your agent in a project and ask, for example:

> Use subcontractor to have an agent read this project and explain how it works.

**4. Watch it work.**

```bash
subcontractor dashboard
```

## Everyday use

You talk to your own agent as usual, and it deals with the rest:

> Have two agents look into this bug independently, then compare what they found.

> Get the tests for the parser written by a cheap model while we go on with the
> design.

> What are my runs doing? Did any of them get stuck?

A run is given to an agent called `plan`, which is meant to look and report, or
`build`, which changes files. To stop a run, ask your agent or press *Cancel run* on the
dashboard. Each run has a state:

| State | Meaning |
| --- | --- |
| Running | At work |
| Needs input, needs permission | Waits for an answer, from your agent or from you on the dashboard |
| Completed | Finished; the result is kept for seven days |
| Failed, interrupted | Stopped by an error or a restart, and can be continued with a message |

Agents delegate more readily when they know that you want them to. A few lines in
your `CLAUDE.md` or `AGENTS.md` help:

```markdown
Use the subcontractor MCP for research, tests and well-defined changes. Give each
run a title and a complete task: it does not see our conversation. Use the agent
`plan` for investigations and `build` for changes, and check the diff before you
accept a change.
```

### Commands

| Command | |
| --- | --- |
| `subcontractor dashboard` | Open the dashboard, signed in |
| `subcontractor doctor` | Say what is wrong, if anything |
| `subcontractor setup --model provider/model` | Change the default model; `opencode models` lists them |
| `subcontractor uninstall` | Remove the service, keep your saved runs, and say how to remove the rest |

To upgrade, run `uv tool upgrade subcontractor` and then `subcontractor setup`.

The service starts when you log in and stops when you log out. To keep it running all
the time, for example on a server, run `loginctl enable-linger` once.

## Models and your data

Whatever an agent reads is sent to the provider of its model. The free models differ
in what they do with it. The two that setup prefers, DeepSeek V4.1 Flash Free and Hy4
flash Free, keep nothing, according to OpenCode's documentation. Others may keep your
text or train on it. See [Free models and your data](docs/models.md#free-models-and-your-data)
before you use them for anything confidential.

To use other models, sign in to their provider with `opencode auth login`, then
choose the default in the dashboard's settings. Your agent can also name a model for
a single run. Models of the Codex CLI [work too](docs/models.md#runs-in-codex).

## Safety

- **The agents work with your rights.** They can run commands and change files,
  within what OpenCode's permission settings allow. `plan` has no tools for editing
  your files, but it can run commands, and a command can change them. A
  [read-only profile](docs/profiles.md) has no tools for either, but forbid its
  subagents too, as they may have them. For code or tasks you don't trust, use a
  container or a separate account.
- **The service has no sign-in.** It listens on this machine only, but any user or
  program on it can reach it. Don't expose the port to a network without something in
  front of it that checks who is calling.

More in [Safety and access](docs/configuration.md#safety-and-access).

## Documentation

| | |
| --- | --- |
| [Working with runs](docs/runs.md) | The tools, waiting for results, questions, subagents |
| [Models](docs/models.md) | Free models, choosing models, quotas, Codex |
| [The dashboard](docs/dashboard.md) | What it shows and does, token figures, sign-in |
| [Agent profiles](docs/profiles.md) | Agents with their own instructions and tools |
| [When something goes wrong](docs/reliability.md) | Restarts, provider errors, silent agents, clean-up |
| [Installation and configuration](docs/configuration.md) | Without systemd, settings, upgrades |

## About this project

I wrote Subcontractor for my own workstation, where several agents share one service,
and I use it every day on Linux. The tests also pass on macOS, where I have not tried
it for real and you have to [start the service yourself](docs/configuration.md#other-ways-to-run-it).
Windows is not supported.

It is shared as it is. [Issues and pull requests](CONTRIBUTING.md) are welcome, but I
can't promise support or a stable interface.

[MIT licence](LICENSE)
