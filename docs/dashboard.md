# The dashboard

`subcontractor dashboard` opens it in your browser, signed in. You can also ask the
agent you work with to open it.

It shows every run as it happens, grouped into *Needs attention*,
*Running* and *Finished*. A run is listed under its title (`run_agent`'s `title`,
or else the first line of the task). Open one to see its task, its questions and
permission requests, its result, the subagents it started and its activity.
Once a run has finished, *Result* is its final reply; *Show everything it wrote*
adds what came before. Replies are drawn from their Markdown; links stay text.
Viewing reads the controller's memory only and never contacts OpenCode, except
when you open a subagent (its latest report and recent tool calls) or need the
list of models.

It can also act on a run, in the same way as the tools:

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

## Keyboard

`/` focuses the filter, `j`/`k` move between runs, `Esc` clears the
selection, and `Ctrl`+`Enter` sends a message from the message box.

## Token use and cost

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
  shows, for each model, the tokens a minute now, the busiest minute of the last
  hour, a bar per minute for the last hour, and the totals for the last hour and
  the last 24 hours. A run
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

## Address, sign-in and protection

It is on by default at port 8095 (`--dashboard-port`, or
`OPENCODE_SUBAGENTS_DASHBOARD_PORT`; `0` turns it off). It listens on its own
port, never on the MCP port that tunnels and clients use, on both loopback addresses (`127.0.0.1` and,
where available, `::1`), and is served only as `http://subagents.localhost:PORT/`
so that its cookie is not sent to other local web servers; `127.0.0.1:PORT` and
`localhost:PORT` redirect there. The cookie is named after the port, so the
dashboards of two deployments do not sign each other out. If the port is
invalid or either loopback address is already taken, the MCP server logs the
error and carries on without the dashboard.

Agents get the login link from the `open_dashboard` tool. It is also kept in
`dashboard.url` beside the run-state database, by default in
`~/.local/state/opencode-subagents/`.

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
- what agents write is never treated as HTML: headings, lists, tables and code are
  drawn from its Markdown, and links and images stay text;
- permission requests are shown in full, apart from IDs that only say where in the
  session they came from; control, bidirectional and other invisible characters
  and long runs of blank space are made visible; requests keep the order they
  arrived in, and their buttons ignore clicks for a moment whenever one
  appears or moves.

Browsers send a cookie to every port of a host, so another program listening
on some other port of `subagents.localhost` could receive the session cookie
if a web page sent the browser there. That needs a hostile local process,
which could already drive every run through the unauthenticated MCP port, so
the dashboard adds no new exposure; it would matter once the MCP port itself
requires authentication.
