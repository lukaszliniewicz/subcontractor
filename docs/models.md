# Models

A model is written as `provider/model`, optionally with a reasoning effort:
`provider/model#high`. Which ones you can use depends on the providers OpenCode is
signed in to (`opencode auth login`).

## Free models and your data

OpenCode offers a few models free of charge and without an account, for a limited
time and with a daily limit of requests. `subcontractor setup` chooses one of them
if the default model cannot be used. They differ in what happens to the text you
send, which includes the files an agent reads:

- **DeepSeek V4.1 Flash Free** and **Hy4 flash Free** keep nothing and are not
  trained on it, according to OpenCode's documentation on 24 December 2026. Setup
  prefers these two and never adds another free model as a fallback.
- **The others** may keep what you send, and some train on it.

The terms change, so look at [OpenCode's list](https://opencode.ai/docs/console/models/#privacy)
before you send anything confidential.

## Choosing a model

A run uses the first of these that is set:

1. the model named in `run_agent(model="provider/model")`,
2. the model in the agent's profile,
3. the service's default.

The preset default is `opencode-go/deepseek-v4.1-flash`, which needs an
[OpenCode Go](https://opencode.ai/docs/console/go/) plan. Change it with
`subcontractor setup --model provider/model`, in the dashboard's settings or with
`configure_models(default_model=...)`.

**Finding one.** `find_models("kimi k3")` turns a name into the exact ID and shows
price, context window, reasoning efforts and whether the model may be used. A price of
0 can also mean that a subscription pays for it. `list_models(include_available=true)`
lists them all.

**Changing the model of a run.** `switch_agent_model(run_id, model)` applies from the
next turn. It does not stop the present one: if that hangs, send a message with
`delivery="interrupt"` afterwards.

**Fallbacks.** When a provider keeps failing or its quota is used up, a run moves on to
the first model of `fallback_models` that can still be used (see
[Provider errors](reliability.md#provider-errors)). Nothing else changes a run's model
by itself.

### Limiting which models may be used

By default (`model_access="catalogue"`) a run may use every model of the providers that
OpenCode is connected to. With `configure_models(model_access="allowlist")` it may use
only the allowed ones; allowing a model includes its reasoning efforts. In both modes
the default and the fallbacks have to be on the list.

| `configure_models` | Effect |
| --- | --- |
| `add_models`, `remove_models` | Change the list of allowed models |
| `allowed_models` | Replace the whole list |
| `default_model` | Change the default. The old one becomes the first fallback unless you give `fallback_models` as well |
| `fallback_models` | Replace the fallbacks, in order |
| `expected_revision` | Refuse the change if somebody else has made one since you read revision N |

Changes are saved and apply to new runs. The fallbacks also apply to runs at work, except
to those that were started with their own. Every connected client can change all of this.
To set a limit that no client can change, put `OPENCODE_SUBAGENTS_MODEL_CEILING` into the
service's environment.

Providers that only a project's own `opencode.json` defines are not seen yet.

## Checking the quota first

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
[database of its own](configuration.md#opencodes-database)). A Go API key alone is not enough.
The route is experimental; I verified it on OpenCode 2.6.6.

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
