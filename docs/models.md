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

New runs choose models in this order:

1. The optional `run_agent(model="provider/model")` override.
2. The requested primary agent profile's explicit model.
3. The persisted default model in `list_models`.

The preset default is `opencode-go/deepseek-v4.1-flash`, which needs an
[OpenCode Go](https://opencode.ai/docs/console/go/) plan. Change it with
`subcontractor setup --model provider/model`, in the dashboard's settings or with
`configure_models(default_model=...)`.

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
fallback_models=["provider/other-model"],
expected_revision=N)`
saves a change in this deployment's **private SQLite state**; concurrent
orchestrators should send the revision they previously read to avoid
accidentally replacing another client's policy. Either argument may be
omitted to preserve that part. The first allowed `fallback_models` entry is
the model a run switches to when its provider keeps failing with transient
errors (see [Provider errors](reliability.md#provider-errors));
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
