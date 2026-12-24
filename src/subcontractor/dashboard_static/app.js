// Subcontractor operator dashboard: a live view driven by /api/events, with run
// controls that post to the same operations the MCP tools use.
// Every piece of run data is untrusted text, so the DOM is built with
// textContent and never with HTML strings.

import { replyNodes } from "./reply.js";

const PHASES = {
  running: { label: "Running", tone: "run" },
  needs_permission: { label: "Needs permission", tone: "attn" },
  needs_input: { label: "Needs input", tone: "attn" },
  cancel_unconfirmed: { label: "Cancel unconfirmed", tone: "fail" },
  failed: { label: "Failed", tone: "fail" },
  completed: { label: "Completed", tone: "done" },
  cancelled: { label: "Cancelled", tone: "idle" },
  interrupted: { label: "Interrupted", tone: "idle" },
};

const GROUPS = [
  { key: "attention", label: "Needs attention", tone: "attn" },
  { key: "running", label: "Running", tone: "run" },
  { key: "finished", label: "Finished" },
];

const RECENT_FAILURE_S = 24 * 3600;
const QUIET_AFTER_S = 120;
const FINISHED_PREVIEW = 25;
const MAX_ACTIVITY = 500;
const OUTPUT_PAGE = 50000;
const LONG_TEXT = 220;
const SLOT_LIMIT = 24;
const MODELS_SHOWN = 80;
const MODELS_FRESH_MS = 60000;
const FINISHED_KEY = "subagents.finishedOpen";
const USAGE_KEY = "subagents.usageOpen";
const SVG_NS = "http://www.w3.org/2000/svg";
const MAX_MESSAGE_CHARS = 100000;
const ARM_MS = 4000;
const SETTLE_MS = 750;

const DELIVERY = {
  queue: {
    label: "Queue",
    hint: "Waits for the current turn to finish, then runs.",
    done: "Queued for the next turn.",
  },
  steer: { label: "Steer", hint: "Joins the turn in progress as extra context.", done: "Sent into the current turn." },
  interrupt: {
    label: "Interrupt",
    hint: "Stops the current turn, then sends this as the next one.",
    done: "Interrupted; your message starts the next turn.",
  },
};

const REFUSED_STATUS = {
  cancel_unconfirmed: "Cancel sent, but OpenCode has not confirmed it yet.",
};

// What the activity log says about a question once it is no longer pending.
const INPUT_OUTCOME = {
  answered: "answered",
  dismissed: "dismissed",
  already_settled: "already settled elsewhere",
  not_found: "gone from OpenCode",
  no_longer_pending: "no longer waiting",
};

const PERMISSION_DONE = {
  once: "Allowed once.",
  always: "Allowed, and saved as a rule for this project.",
  reject: "Rejected.",
};

const CHILD_STATUS = {
  running: { label: "Working", tone: "run" },
  completed: { label: "Done", tone: "done" },
  failed: { label: "Failed", tone: "fail" },
  interrupted: { label: "Interrupted", tone: "idle" },
  idle: { label: "Idle", tone: "idle" },
};

// How a run's subagent setting reads in a sentence, and the choices offered.
const SUBAGENT_TEXT = { inherit: "as its agent allows", none: "none", ask: "ask each time", all: "any" };
const SUBAGENT_CHOICES = [
  ["inherit", "As the agent allows"],
  ["none", "None"],
  ["ask", "Ask each time"],
  ["all", "Any"],
];
const CHILD_REFRESH_MS = 5000;
const CHILD_RETRY_MS = 15000;
const MAX_CHILD_DEPTH = 4;

// Phases in which a run can still be stopped; a stopped run takes no messages.
const CANCELLABLE = new Set(["running", "needs_permission", "needs_input", "interrupted", "cancel_unconfirmed"]);
const STOPPED = new Set(["cancelled", "cancel_unconfirmed"]);
const LIVE = new Set(["running", "needs_permission", "needs_input"]);
// Phases in which a run, its sessions and its record can be deleted.
const DELETABLE = new Set(["completed", "failed", "cancelled", "interrupted"]);

const state = {
  snapshot: null,
  selectedId: null,
  filter: "",
  finishedOpen: readPreference(FINISHED_KEY, true),
  usageOpen: readPreference(USAGE_KEY, false),
  showAllFinished: false,
  visibleIds: [],
  detail: null,
  detailBusy: false,
  detailAgain: false,
  delivery: "queue",
  drafts: new Map(),
  inflight: new Set(),
  signedOut: false,
  // Child reports fetched on demand, by session ID, and which are open.
  childReports: new Map(),
  openChildren: new Set(),
  notice: null,
  // Models that runs may use, fetched when a list of them is needed.
  models: [],
  modelsAt: 0,
};

const els = {
  connection: document.getElementById("connection"),
  problem: document.getElementById("service-problem"),
  capacity: document.getElementById("capacity"),
  usageToggle: document.getElementById("usage-toggle"),
  usage: document.getElementById("usage"),
  groups: document.getElementById("run-groups"),
  detail: document.getElementById("detail"),
  filter: document.getElementById("filter"),
};

// ---------------------------------------------------------------- helpers

function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props ?? {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : String(child));
  }
  return el;
}

function readPreference(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : JSON.parse(raw);
  } catch {
    return fallback;
  }
}

function writePreference(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Storage can be unavailable; the preference simply is not kept.
  }
}

const clockFormat = new Intl.DateTimeFormat("en-GB", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});
const dateFormat = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
});
const numberFormat = new Intl.NumberFormat("en-GB");

function now() {
  return Date.now() / 1000;
}

function duration(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 5) return "now";
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const hours = Math.floor(m / 60);
  if (hours < 10) return m % 60 ? `${hours}h ${m % 60}m` : `${hours}h`;
  if (hours < 48) return `${hours}h`;
  return `${Math.floor(hours / 24)}d`;
}

function ago(timestamp) {
  const text = duration(now() - timestamp);
  return text === "now" ? "just now" : `${text} ago`;
}

function sinceNode(timestamp, mode) {
  return h("span", {
    dataset: { since: String(timestamp), mode },
    text: mode === "ago" ? ago(timestamp) : duration(now() - timestamp),
  });
}

function phaseOf(phase) {
  return PHASES[phase] ?? { label: phase, tone: "idle" };
}

// Runs saved by an older version have no title.
function titleOf(run) {
  return run.title || "Untitled run";
}

function shortModel(model) {
  if (!model) return "default model";
  const index = model.lastIndexOf("/");
  return index >= 0 ? model.slice(index + 1) : model;
}

function shortPath(path) {
  const home = state.snapshot?.dashboard?.home;
  let display = path;
  if (home && (path === home || path.startsWith(`${home}/`))) {
    display = `~${path.slice(home.length)}`;
  }
  const parts = display.split("/");
  if (display.length > 52 && parts.length > 4) {
    display = [parts[0], "…", ...parts.slice(-2)].join("/");
  }
  return display;
}

// 1234 -> "1.2k", 1500000 -> "1.5M": token counts are read, not summed.
function compact(value) {
  const n = Math.round(value);
  if (n < 1000) return String(n);
  for (const [limit, suffix] of [
    [1e9, "G"],
    [1e6, "M"],
    [1e3, "k"],
  ]) {
    if (n >= limit) {
      const scaled = n / limit;
      return `${scaled >= 100 ? Math.round(scaled) : scaled.toFixed(1).replace(/\.0$/, "")}${suffix}`;
    }
  }
  return String(n);
}

function money(cost) {
  return cost < 0.01 ? `$${cost.toFixed(4)}` : `$${cost.toFixed(2)}`;
}

// A cost of zero beside real token counts means the provider reported none
// (OpenCode Go, free models), so it is never printed as "$0.00".
function costText(sums) {
  switch (sums.cost_status) {
    case "reported":
      return money(sums.cost);
    case "partial":
      return `≥ ${money(sums.cost)}`;
    case "unreported":
      return "not reported";
    default:
      return "–";
  }
}

function costTitle(sums) {
  switch (sums.cost_status) {
    case "reported":
      return "OpenCode's estimate from its price table for this model, not an invoice.";
    case "partial":
      return "Only some of these tokens came with a cost, so the real figure is higher.";
    case "unreported":
      return "The provider reports no cost for this model (for example OpenCode Go or a free model). That does not mean the use was free.";
    default:
      return null;
  }
}

function tokenBreakdown(sums) {
  const parts = [
    `${numberFormat.format(sums.input)} input`,
    `${numberFormat.format(sums.output)} output`,
    `${numberFormat.format(sums.reasoning)} reasoning`,
    `${numberFormat.format(sums.cache_read)} cache read`,
    `${numberFormat.format(sums.cache_write)} cache write`,
  ];
  return parts.join(" · ");
}

function plural(count, one, many) {
  return `${numberFormat.format(count)} ${count === 1 ? one : many}`;
}

function subagentText(setting) {
  if (Array.isArray(setting)) return setting.length ? `only ${setting.join(", ")}` : "none";
  return SUBAGENT_TEXT[setting] ?? SUBAGENT_TEXT.inherit;
}

function groupOf(run, at) {
  if (["needs_permission", "needs_input", "cancel_unconfirmed"].includes(run.phase)) return "attention";
  if (run.phase === "failed" && at - run.created_at < RECENT_FAILURE_S) return "attention";
  if (run.phase === "running") return "running";
  return "finished";
}

function lastSeen(run) {
  return run.last_activity_at ?? run.created_at;
}

function isQuiet(run, at) {
  return run.phase === "running" && at - lastSeen(run) > QUIET_AFTER_S;
}

function matchesFilter(run) {
  if (!state.filter) return true;
  const haystack = [titleOf(run), run.run_id, run.session_id, run.agent, run.model ?? "", run.path, run.phase]
    .join(" ")
    .toLowerCase();
  return state.filter
    .toLowerCase()
    .split(/\s+/)
    .every((term) => haystack.includes(term));
}

// ---------------------------------------------------------------- connection

function setConnection(kind, text) {
  els.connection.dataset.state = kind;
  els.connection.textContent = text;
}

let events = null;

function connect() {
  const source = new EventSource("/api/events");
  events = source;
  source.addEventListener("open", () => setConnection("live", "Live"));
  source.addEventListener("state", (event) => {
    setConnection("live", "Live");
    onSnapshot(JSON.parse(event.data));
  });
  source.addEventListener("error", async () => {
    setConnection("reconnecting", "Reconnecting…");
    try {
      const response = await fetch("/api/state", { cache: "no-store" });
      if (response.status === 401) {
        source.close();
        events = null;
        showSignedOut();
      }
    } catch {
      // The service is down or restarting; EventSource keeps retrying.
    }
  });
}

// A hidden tab gives its stream back: browsers allow six connections per host,
// and a control request must never queue behind other tabs' idle streams.
function onVisibility() {
  if (document.hidden) {
    events?.close();
    events = null;
    if (!state.signedOut) setConnection("paused", "Paused");
  } else if (!events && !state.signedOut) {
    setConnection("connecting", "Connecting…");
    connect();
  }
}

function showSignedOut() {
  state.signedOut = true;
  setConnection("signed-out", "Signed out");
  document.querySelector(".board").replaceChildren(
    h(
      "section",
      { class: "signed-out" },
      h("h2", { text: "This browser is no longer signed in" }),
      h("p", {
        text: "Reload the page to see how to sign in again.",
      }),
    ),
  );
}

// ---------------------------------------------------------------- snapshot

function onSnapshot(snapshot) {
  state.snapshot = snapshot;
  document.body.classList.toggle("no-runs", !snapshot.runs.length);
  renderService();
  renderUsage();
  renderRuns();
  if (state.selectedId) syncDetail();
  else renderNoSelection();
}

// ---------------------------------------------------------------- usage

function bars(model) {
  const width = 120;
  const height = 22;
  const top = Math.max(1, ...model.series_fresh);
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("class", "bars");
  svg.setAttribute("role", "img");
  svg.setAttribute(
    "aria-label",
    `New tokens per minute over the last hour, busiest minute ${compact(model.peak_fresh)}`,
  );
  const step = width / model.series_fresh.length;
  model.series_fresh.forEach((value, index) => {
    if (value <= 0) return;
    const barHeight = Math.max(1, (value / top) * (height - 1));
    const rect = document.createElementNS(SVG_NS, "rect");
    rect.setAttribute("x", (index * step).toFixed(2));
    rect.setAttribute("y", (height - barHeight).toFixed(2));
    rect.setAttribute("width", Math.max(1, step - 0.6).toFixed(2));
    rect.setAttribute("height", barHeight.toFixed(2));
    svg.append(rect);
  });
  return svg;
}

function usageCell(sums) {
  const cached = sums.cache_read + sums.cache_write;
  return h(
    "td",
    { class: "num", title: tokenBreakdown(sums) },
    compact(sums.fresh),
    cached ? h("span", { class: "sub", text: `+${compact(cached)} cached` }) : null,
  );
}

function renderUsage() {
  const usage = state.snapshot.usage;
  const models = usage?.models ?? [];
  const open = state.usageOpen && models.length > 0;
  els.usageToggle.hidden = models.length === 0;
  els.usageToggle.setAttribute("aria-expanded", String(open));
  els.usage.hidden = !open;
  const hour = models.reduce((sum, model) => sum + model.hour.fresh, 0);
  els.usageToggle.textContent = `${compact(hour)} tokens in the last hour`;
  const nodes = [];
  if (open) {
    const rows = models.map((model) =>
      h(
        "tr",
        {},
        h("th", { scope: "row", class: "mono", title: model.model, text: model.model }),
        h("td", { class: "spark" }, bars(model)),
        h(
          "td",
          { class: "num", title: `${numberFormat.format(Math.round(model.rate_total))} a minute with cache reads` },
          `${compact(model.rate_fresh)}`,
          h("span", { class: "sub", text: `${compact(model.rate_total)} with cache` }),
        ),
        h(
          "td",
          { class: "num", title: `${numberFormat.format(model.peak_total)} with cache reads` },
          compact(model.peak_fresh),
          h("span", { class: "sub", text: `${compact(model.peak_total)} with cache` }),
        ),
        usageCell(model.hour),
        usageCell(model.day),
        h(
          "td",
          { class: "num", title: costTitle(model.day) },
          h("span", { class: model.day.cost_status === "unreported" ? "unreported" : null, text: costText(model.day) }),
        ),
      ),
    );
    nodes.push(
      h(
        "div",
        { class: "usage-scroll" },
        h(
          "table",
          { class: "usage-table" },
          h(
            "thead",
            {},
            h(
              "tr",
              {},
              h("th", { scope: "col", text: "Model" }),
              h("th", { scope: "col", text: "Last hour, by minute" }),
              h("th", { scope: "col", class: "num", text: "Tokens a minute now" }),
              h("th", { scope: "col", class: "num", text: "Busiest minute" }),
              h("th", { scope: "col", class: "num", text: "Last hour" }),
              h("th", { scope: "col", class: "num", text: "Last 24 hours" }),
              h("th", { scope: "col", class: "num", text: "Cost, 24 hours" }),
            ),
          ),
          h("tbody", {}, rows),
        ),
        h("p", {
          class: "usage-note",
          text:
            "New tokens are input, output and reasoning; cached ones are listed apart. Cost is OpenCode's estimate. " +
            "“Not reported” does not mean free." +
            (usage.complete ? "" : " Saved history could not be read, so totals start at the last restart."),
        }),
      ),
    );
  }
  els.usage.replaceChildren(...nodes);
}

function dot(tone) {
  return h("span", { class: "dot", dataset: { tone } });
}

function slots(capacity) {
  const { occupied, launching, max } = capacity;
  if (max > SLOT_LIMIT) {
    return h("meter", { min: 0, max, value: Math.min(max, occupied + launching) });
  }
  const cells = [];
  for (let index = 0; index < max; index += 1) {
    let kind = "";
    if (index < occupied) kind = "used";
    else if (index < occupied + launching) kind = "launching";
    cells.push(h("i", { class: kind }));
  }
  return h("span", { class: "slots", "aria-hidden": "true" }, cells);
}

function renderService() {
  const { service } = state.snapshot;
  const { occupied, launching, max } = service.capacity;
  let problem = "";
  if (service.closing) problem = "The service is stopping";
  else if (!service.monitoring) problem = "Runs are not being watched: restart the service";
  els.problem.textContent = problem;
  els.capacity.title = launching ? `${launching} more starting` : "";
  els.capacity.replaceChildren(slots(service.capacity), `${occupied} of ${max} runs active`);
}

// ---------------------------------------------------------------- runs list

function runRow(run, at) {
  const phase = phaseOf(run.phase);
  const meta = [];
  if (run.phase === "running") {
    if (isQuiet(run, at)) {
      meta.push(h("span", { class: "quiet" }, "quiet for ", sinceNode(lastSeen(run), "for")));
    }
  }
  // One is what the status already says.
  if (run.pending_permission_count > 1) {
    meta.push(
      h("span", {
        class: "badge",
        dataset: { tone: "attn" },
        text: `${run.pending_permission_count} permissions`,
      }),
    );
  }
  if (run.pending_input_count > 1) {
    meta.push(
      h("span", {
        class: "badge",
        dataset: { tone: "attn" },
        text: `${run.pending_input_count} questions`,
      }),
    );
  }
  if (run.retry_due_at) {
    meta.push(
      h("span", {
        class: "badge",
        dataset: { tone: "attn" },
        text: "retrying",
        title: `Provider error; the service resumes this run at ${clockFormat.format(run.retry_due_at * 1000)}.`,
      }),
    );
  }
  for (const code of run.flags ?? []) {
    const flag = FLAG_LABELS[code];
    meta.push(
      h("span", {
        class: "badge",
        dataset: { tone: "attn" },
        text: flag?.label ?? code,
        title: flag?.title ?? null,
      }),
    );
  }
  if (run.warning) meta.push(h("span", { class: "badge", dataset: { tone: "attn" }, text: "warning" }));
  if (run.child_count) {
    const working = LIVE.has(run.phase) && run.child_running ? `, ${run.child_running} working` : "";
    meta.push(h("span", { class: "badge", text: `${plural(run.child_count, "subagent", "subagents")}${working}` }));
  }

  return h(
    "li",
    {},
    h(
      "button",
      {
        type: "button",
        class: "run",
        dataset: { tone: phase.tone, runId: run.run_id },
        "aria-current": run.run_id === state.selectedId ? "true" : null,
        onclick: () => select(run.run_id),
      },
      h("span", { class: "rail" }),
      h(
        "span",
        { class: "run-main" },
        h(
          "span",
          { class: "run-top" },
          h("span", { class: run.title ? "run-title" : "run-title untitled", text: titleOf(run) }),
          h(
            "span",
            { class: "run-age", title: `Started ${dateFormat.format(run.created_at * 1000)}` },
            sinceNode(run.created_at, "for"),
          ),
        ),
        h(
          "span",
          { class: "run-line" },
          h("span", { class: "phase", text: phase.label }),
          h("span", { text: run.agent }),
          h("span", { text: shortModel(run.model), title: run.model ?? null }),
          h("span", { text: run.path.split("/").pop() || "/", title: run.path }),
        ),
        meta.length ? h("span", { class: "run-meta" }, meta) : null,
      ),
    ),
  );
}

function renderRuns() {
  const at = now();
  const runs = state.snapshot.runs.filter(matchesFilter);
  const buckets = { attention: [], running: [], finished: [] };
  for (const run of runs) buckets[groupOf(run, at)].push(run);

  const hadFocus = els.groups.contains(document.activeElement);
  const sections = [];
  state.visibleIds = [];

  for (const group of GROUPS) {
    const items = buckets[group.key];
    if (!items.length) continue;
    const finished = group.key === "finished";
    const open = !finished || state.finishedOpen;
    const shown = finished && !state.showAllFinished ? items.slice(0, FINISHED_PREVIEW) : items;
    const count = h("span", { class: "count", text: String(items.length) });

    const head = finished
      ? h(
          "h2",
          { class: "group-head" },
          h(
            "button",
            {
              type: "button",
              class: "group-toggle",
              "aria-expanded": String(open),
              onclick: () => {
                state.finishedOpen = !state.finishedOpen;
                writePreference(FINISHED_KEY, state.finishedOpen);
                renderRuns();
              },
            },
            h("span", { text: `${open ? "▾" : "▸"} ${group.label}` }),
            count,
          ),
        )
      : h("h2", { class: "group-head", dataset: { tone: group.tone } }, h("span", { text: group.label }), count);

    const section = h("section", { class: "group" }, head);
    if (open) {
      section.append(
        h(
          "ul",
          { class: "run-list" },
          shown.map((run) => runRow(run, at)),
        ),
      );
      for (const run of shown) state.visibleIds.push(run.run_id);
      if (shown.length < items.length) {
        section.append(
          h("button", {
            type: "button",
            class: "more",
            text: `Show all ${items.length} finished runs`,
            onclick: () => {
              state.showAllFinished = true;
              renderRuns();
            },
          }),
        );
      }
    }
    sections.push(section);
  }

  if (!sections.length) {
    const text = state.snapshot.runs.length ? "No runs match this filter." : "No runs yet.";
    sections.push(h("p", { class: "empty", text }));
  }
  els.groups.replaceChildren(...sections);

  if (hadFocus && state.selectedId) {
    els.groups.querySelector(`[data-run-id="${CSS.escape(state.selectedId)}"]`)?.focus();
  }
}

// ---------------------------------------------------------------- selection

function select(runId) {
  if (runId) {
    history.replaceState(null, "", `#run=${encodeURIComponent(runId)}`);
  } else {
    history.replaceState(null, "", location.pathname);
  }
  applySelection(runId);
}

const RUN_ID = /^run_[0-9a-f]{1,64}$/;

function selectionFromHash() {
  // The hash is attacker-reachable (any site can link here), so parse defensively.
  const match = /^#run=(.+)$/.exec(location.hash);
  if (!match) return null;
  try {
    const runId = decodeURIComponent(match[1]);
    return RUN_ID.test(runId) ? runId : null;
  } catch {
    return null;
  }
}

function applySelection(runId) {
  if (runId === state.selectedId) return;
  state.selectedId = runId;
  state.delivery = "queue";
  state.detail = null;
  state.childReports.clear();
  state.openChildren.clear();
  document.body.classList.toggle("has-selection", Boolean(runId));
  if (state.snapshot) renderRuns();
  if (!runId) {
    view.noSelection = null;
    renderNoSelection();
    return;
  }
  els.detail.replaceChildren(h("p", { class: "empty", text: "Loading…" }));
  loadDetail();
}

function command(label, text) {
  return [h("dt", { text: label }), h("dd", {}, h("code", { text }), copyButton(text, `the command for ${label}`))];
}

// What the right-hand side says while no run is open: for a newcomer, how to
// get a first one.
function renderNoSelection() {
  if (state.selectedId || !state.snapshot) return;
  const url = state.snapshot.dashboard?.mcp_url;
  const isNew = !state.snapshot.runs.length && !state.notice;
  const kind = isNew ? "new" : (state.notice ?? "pick");
  if (view.noSelection === kind) return;
  view.noSelection = kind;
  const notice = state.notice;
  state.notice = null;
  if (!isNew) {
    els.detail.replaceChildren(
      h("p", {
        class: "empty",
        role: notice ? "status" : null,
        text: notice ?? "Choose a run to read its result, answer its questions or send it a message.",
      }),
    );
    return;
  }
  els.detail.replaceChildren(
    h(
      "div",
      { class: "welcome" },
      h("h2", { text: "Start your first run" }),
      h("p", { text: "Runs are started by the agent you already work with. They appear here as they happen." }),
      url
        ? h(
            "div",
            {},
            h("h3", { text: "1. Connect your agent" }),
            h(
              "dl",
              { class: "commands" },
              command("Claude Code", `claude mcp add --transport http --scope user subcontractor ${url}`),
              command("Codex", `codex mcp add subcontractor --url ${url}`),
              command("Another MCP client", url),
            ),
            h("h3", { text: "2. Ask it to hand something over" }),
          )
        : null,
      h("p", {
        class: "sample",
        text: "“Use subcontractor to have an agent read this project and explain how it works.”",
      }),
    ),
  );
}

function syncDetail() {
  const runId = state.selectedId;
  if (!runId) return;
  const run = state.snapshot.runs.find((item) => item.run_id === runId);
  const detail = state.detail;
  if (!run) {
    if (detail?.run) renderMissing();
    return;
  }
  if (!detail) return;
  const known = detail.run;
  const changed =
    run.activity_cursor !== detail.cursor ||
    run.output_chars !== detail.output.total ||
    run.phase !== known.phase ||
    run.pending_permission_count !== detail.permissions.length ||
    run.pending_input_count !== detail.inputs.length ||
    run.error !== known.error ||
    run.warning !== known.warning ||
    run.child_count !== detail.children.length ||
    run.child_running !== known.child_running;
  if (changed) {
    loadDetail();
  } else {
    detail.run = run;
    renderDetailHead();
    renderControls();
  }
}

async function loadDetail() {
  const runId = state.selectedId;
  if (!runId) return;
  if (state.detailBusy) {
    state.detailAgain = true;
    return;
  }
  state.detailBusy = true;
  const incremental = state.detail?.runId === runId;
  const query = incremental ? `?cursor=${state.detail.cursor}` : "";
  try {
    const response = await fetch(`/api/runs/${encodeURIComponent(runId)}${query}`, { cache: "no-store" });
    if (state.selectedId !== runId) return;
    if (response.status === 401) {
      showSignedOut();
      return;
    }
    if (response.status === 404) {
      renderMissing();
      return;
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    applyDetail(runId, await response.json(), incremental);
  } catch (error) {
    if (state.selectedId === runId && !state.detail) {
      els.detail.replaceChildren(h("p", { class: "empty", text: `Could not load this run (${error.message}).` }));
    }
  } finally {
    state.detailBusy = false;
    if (state.detailAgain) {
      state.detailAgain = false;
      loadDetail();
    }
  }
}

function applyDetail(runId, body, incremental) {
  const fresh = !incremental || !state.detail;
  if (fresh) {
    state.detail = {
      runId,
      activity: [],
      cursor: 0,
      gap: false,
      output: { start: body.output_tail_offset, text: "", total: 0 },
      replyOffset: null,
      task: "",
      // Whether to show all that was written, or the final reply alone.
      whole: false,
      earlierBusy: false,
      earlierGone: false,
      permissionOrder: new Map(),
      inputOrder: new Map(),
    };
    buildDetailSkeleton();
  }
  const detail = state.detail;
  detail.run = body.run;
  detail.permissions = body.permissions;
  detail.inputs = body.inputs ?? [];
  detail.children = body.children ?? [];
  detail.replyOffset = body.reply_offset ?? null;
  detail.task = body.task ?? "";
  if (body.activity_gap) detail.gap = true;

  const seen = new Set(detail.activity.map((entry) => entry.seq));
  for (const entry of body.activity) {
    if (!seen.has(entry.seq)) detail.activity.push(entry);
  }
  if (detail.activity.length > MAX_ACTIVITY) {
    detail.activity.splice(0, detail.activity.length - MAX_ACTIVITY);
  }
  detail.cursor = body.activity_cursor;
  mergeOutput(detail.output, body.output_tail, body.output_tail_offset, body.output_total);
  renderDetail();
}

// The service counts characters. JavaScript counts an emoji as two units, so
// its positions have to be converted.
function charCount(text) {
  return text.length - (text.match(/[\ud800-\udbff][\udc00-\udfff]/g)?.length ?? 0);
}

function unitsOf(text, chars) {
  if (!/[\ud800-\udbff]/.test(text)) return chars;
  let units = 0;
  for (let count = 0; count < chars && units < text.length; count += 1) {
    units += text.codePointAt(units) > 0xffff ? 2 : 1;
  }
  return units;
}

function mergeOutput(output, tail, offset, total) {
  const end = output.start + charCount(output.text);
  if (!output.text || offset < output.start || offset > end) {
    output.start = offset;
    output.text = tail;
  } else {
    output.text = output.text.slice(0, unitsOf(output.text, offset - output.start)) + tail;
  }
  output.total = total;
}

// ---------------------------------------------------------------- detail view

const view = {};

function buildDetailSkeleton() {
  view.title = h("h2", { class: "detail-title" });
  view.headStatus = h("p", { class: "head-status", role: "status" });
  view.line = h("p", { class: "detail-line" });
  view.task = h("details", { class: "task" }, h("summary", { text: "Task" }), h("pre", {}));
  view.permissions = h("div", { class: "notices" });
  view.inputs = buildInputSection();
  view.notices = h("div", { class: "notices" });
  view.activityNote = h("span", { class: "note" });
  view.timeline = h("ol", { class: "timeline", "aria-label": "Activity" });
  view.outputHead = h("span", {});
  view.outputNote = h("span", { class: "note" });
  view.earlier = h("button", { type: "button", class: "text-button", text: "Load earlier", onclick: loadEarlier });
  view.whole = h("button", { type: "button", class: "text-button", onclick: toggleWhole });
  view.copyOutput = copyButton(() => shownOutput().text, "this text");
  view.output = h("div", {
    class: "output reply",
    tabindex: "0",
    role: "region",
    "aria-label": "What the agent wrote",
  });
  view.shownText = null;
  view.children = h("section", { class: "block" });
  view.childNodes = new Map();
  view.childList = null;
  view.noticeSignature = null;
  view.permissionNodes = new Map();
  view.inputNodes = new Map();
  view.facts = h("dl", { class: "facts" });
  const control = buildControls();

  els.detail.replaceChildren(
    h("button", { type: "button", class: "text-button back", text: "← All runs", onclick: () => select(null) }),
    h(
      "header",
      { class: "detail-head" },
      h("div", { class: "detail-top" }, view.title, view.endActions),
      view.line,
      view.headStatus,
      view.task,
    ),
    view.permissions,
    view.inputs,
    view.notices,
    h(
      "section",
      { class: "block", hidden: true },
      h(
        "h3",
        { class: "block-head" },
        view.outputHead,
        h("span", { class: "note" }, view.outputNote, view.earlier, view.whole, view.copyOutput),
      ),
      view.output,
    ),
    view.children,
    control,
    h(
      "section",
      { class: "block" },
      h("h3", { class: "block-head" }, h("span", { text: "Activity" }), view.activityNote),
      view.timeline,
    ),
    h("details", { class: "more-facts" }, h("summary", { text: "IDs, settings and use" }), view.facts),
  );
}

function renderMissing() {
  state.detail = null;
  els.detail.replaceChildren(
    h("button", { type: "button", class: "text-button back", text: "← All runs", onclick: () => select(null) }),
    h("p", {
      class: "empty",
      text: "This run is no longer known to the service. It was deleted, or pruned after its retention period.",
    }),
  );
}

function renderDetail() {
  renderDetailHead();
  renderNotices();
  renderInputs();
  renderControls();
  renderTimeline();
  renderOutput();
  renderChildren();
}

function pathNode(path) {
  // Let long paths wrap after a slash rather than mid-name.
  const parts = path.split("/");
  return h(
    "span",
    {},
    parts.flatMap((part, index) => (index < parts.length - 1 ? [`${part}/`, h("wbr", {})] : [part])),
  );
}

function fact(label, ...value) {
  return h("div", { class: label === "Folder" ? "wide" : null }, h("dt", { text: label }), h("dd", {}, ...value));
}

function copyButton(value, label) {
  return h("button", {
    type: "button",
    class: "copy",
    text: "copy",
    "aria-label": `Copy ${label}`,
    onclick: async (event) => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(typeof value === "function" ? value() : value);
        button.textContent = "copied";
      } catch {
        button.textContent = "failed";
      }
      setTimeout(() => {
        button.textContent = "copy";
      }, 1500);
    },
  });
}

function renderDetailHead() {
  const { run } = state.detail;
  const phase = phaseOf(run.phase);
  const flags = [
    [run.busy, "Control in flight"],
    [run.polling, "Polling OpenCode"],
    [run.cancel_requested, "Cancel requested"],
    [run.model_switching, "Switching model"],
    [run.awaiting_fresh_idle, "Awaiting fresh idle"],
    [run.pruning, "Pruning"],
    [run.profile_reserved, "Profile reserved"],
  ].filter(([on]) => on);

  let profile = "native";
  if (run.managed_profile) profile = run.profile_reserved ? "MCP-managed, reserved" : "MCP-managed";

  view.title.textContent = titleOf(run);
  const line = [
    h("span", { class: "phase", dataset: { tone: phase.tone } }, dot(phase.tone), phase.label),
    h("span", { text: run.agent }),
    h("span", { text: shortModel(run.model), title: run.model ?? null }),
    h("span", { text: shortPath(run.path), title: run.path }),
    h("span", { title: dateFormat.format(run.created_at * 1000) }, "started ", sinceNode(run.created_at, "ago")),
    run.phase === "running" && run.last_activity_at
      ? h("span", {}, "last active ", sinceNode(run.last_activity_at, "ago"))
      : null,
    run.retry_due_at ? h("span", { text: `resumes at ${clockFormat.format(run.retry_due_at * 1000)}` }) : null,
  ];
  view.line.replaceChildren(...line.filter(Boolean));
  view.task.hidden = !state.detail.task;
  const task = view.task.querySelector("pre");
  if (task.textContent !== state.detail.task) task.textContent = state.detail.task;

  const facts = [
    fact("Folder", pathNode(run.path)),
    fact("Run", run.run_id, copyButton(run.run_id, "run ID")),
    fact("Session", run.session_id, copyButton(run.session_id, "session ID")),
    fact("Model", run.model ?? "default model"),
    fact("Profile", profile),
    fact("Subagents", subagentText(run.subagents)),
    run.usage
      ? fact(
          "Tokens",
          h("span", { title: tokenBreakdown(run.usage) }, `${compact(run.usage.fresh)} new`),
          `, ${compact(run.usage.cache_read + run.usage.cache_write)} cached`,
        )
      : null,
    run.usage && run.usage.total > 0
      ? fact("Cost", h("span", { title: costTitle(run.usage), text: costText(run.usage) }))
      : null,
    run.compactions ? fact("Compactions", String(run.compactions)) : null,
    flags.length ? fact("In progress", flags.map(([, label]) => label).join(", ")) : null,
  ];
  // Rebuilt only on change: a copy button that has the focus keeps it.
  const signature = JSON.stringify([run.model, profile, run.subagents, run.usage, run.compactions, flags]);
  if (signature === view.factsSignature && view.facts.childElementCount) return;
  view.factsSignature = signature;
  view.facts.replaceChildren(...facts.filter(Boolean));
}

function pendingQuestion(activity) {
  const calls = new Map();
  for (const entry of activity) {
    if (entry.type === "tool" && entry.data?.tool === "question") {
      calls.set(entry.data.call_id, entry.data.status);
    }
  }
  return [...calls.values()].some((status) => status !== "completed" && status !== "error");
}

function isFlatObject(value) {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.values(value).every((item) => item === null || typeof item !== "object")
  );
}

function display(value, limit = 600) {
  if (typeof value === "string") return value;
  if (isFlatObject(value)) {
    return Object.entries(value)
      .map(([key, item]) => `${key}: ${item}`)
      .join(" · ");
  }
  const text = JSON.stringify(value, null, 1);
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

// Control, zero-width and bidirectional characters can disguise what a
// permission request really asks for, so they are shown as visible codes.
// Tabs and newlines stay as they are.
function isHiddenCharacter(code) {
  return (
    code <= 0x08 ||
    (code >= 0x0b && code <= 0x1f) ||
    (code >= 0x7f && code <= 0x9f) ||
    code === 0xad ||
    code === 0x34f ||
    code === 0x61c ||
    code === 0x115f ||
    code === 0x1160 ||
    (code >= 0x180b && code <= 0x180f) ||
    (code >= 0x200b && code <= 0x200f) ||
    (code >= 0x2028 && code <= 0x202e) ||
    (code >= 0x2060 && code <= 0x2064) ||
    (code >= 0x2066 && code <= 0x206f) ||
    code === 0x2800 ||
    code === 0x3164 ||
    (code >= 0xfe00 && code <= 0xfe0f) ||
    code === 0xfeff ||
    code === 0xffa0 ||
    (code >= 0xe0000 && code <= 0xe007f) ||
    (code >= 0xe0100 && code <= 0xe01ef)
  );
}

function reveal(text) {
  let shown = "";
  for (const char of text) {
    const code = char.codePointAt(0);
    shown += isHiddenCharacter(code) ? `⟨U+${code.toString(16).toUpperCase().padStart(4, "0")}⟩` : char;
  }
  return shown;
}

const BLANK_RUN = /\n(?:[ \t]*\n){3,}/g;
const SPACE_RUN = / {16,}/g;

// Long gaps can push the dangerous part of a command out of sight, so they
// are shown as counts.
function tidy(text) {
  return reveal(text)
    .replace(BLANK_RUN, (run) => `\n⟨${run.split("\n").length - 2} blank lines⟩\n`)
    .replace(SPACE_RUN, (run) => `⟨${run.length} spaces⟩`);
}

function exact(value) {
  // Permission fields are shown whole: a truncated command can hide its tail.
  if (typeof value === "string") return tidy(value);
  if (Array.isArray(value) && value.every((item) => typeof item === "string")) {
    // One bullet per item; a newline inside an item is marked so that it
    // cannot pass for the start of another item.
    return value.map((item) => `• ${tidy(item).replaceAll("\n", "⏎\n  ")}`).join("\n");
  }
  return tidy(JSON.stringify(value, null, 1));
}

// OpenCode lists in `save` the patterns that "always" stores as project rules.
function savedRule(permission) {
  for (const key of ["save", "always"]) {
    const value = permission[key];
    if (Array.isArray(value) && value.every((item) => typeof item === "string")) return { key, patterns: value };
  }
  return null;
}

const PERMISSION_LABELS = { resources: "For" };
const PERMISSION_TITLES = {
  bash: "Run a command",
  shell: "Run a command",
  edit: "Change files",
  subagent: "Start a subagent",
  webfetch: "Open a web page",
  external_directory: "Reach outside the project folder",
};

// IDs that say where in the session a request came from, and nothing about
// what it would allow. Anything else a request holds is always shown.
function isReference(source) {
  return (
    source !== null &&
    typeof source === "object" &&
    Object.entries(source).every(
      ([key, value]) => ["type", "id", "messageID", "callID"].includes(key) && /^\w{1,80}$/.test(value),
    )
  );
}

function permissionBlock(permission, run) {
  const title = permission.action ?? permission.permission ?? permission.type ?? "Permission request";
  const rows = [];
  const add = (label, value) => {
    if (value === undefined || value === null || value === "") return;
    rows.push(h("dt", { text: label }), h("dd", { text: exact(value) }));
  };
  if (permission.sessionID !== run.session_id) add("Asked by", `the subagent in session ${permission.sessionID}`);
  const shown = new Set(["id", "sessionID", "action", "permission", "type"]);
  if (isReference(permission.source)) shown.add("source");
  const rule = savedRule(permission);
  if (rule) shown.add(rule.key);
  // Nested objects become dotted rows so that strings keep their real line
  // breaks (an edit's diff, for one) instead of one escaped JSON line.
  const addAll = (label, value, depth) => {
    if (depth < 3 && value !== null && typeof value === "object" && !Array.isArray(value)) {
      for (const [key, item] of Object.entries(value)) addAll(`${label}.${key}`, item, depth + 1);
      return;
    }
    add(label, value);
  };
  let detailed = false;
  for (const [key, value] of Object.entries(permission)) {
    if (shown.has(key)) continue;
    detailed = true;
    addAll(PERMISSION_LABELS[key] ?? key, value, 0);
  }
  if (rule) {
    const everything = rule.patterns.some((pattern) => pattern.trim() === "*");
    rows.push(
      h("dt", { text: "Always allow saves for the project" }),
      h("dd", {
        class: everything ? "warn" : null,
        text: rule.patterns.length ? exact(rule.patterns) : "nothing",
      }),
    );
  }
  return h(
    "div",
    { class: "permission" },
    h("p", {}, h("strong", { text: PERMISSION_TITLES[title] ?? exact(title), title: exact(title) })),
    h("dl", { class: "kv" }, rows),
    detailed
      ? null
      : h("p", {
          class: "hint",
          text:
            "Only the request ID survived the last service restart. The full request appears when the service " +
            "next checks this run; until then it can be rejected but not allowed.",
        }),
    permissionActions(permission, detailed, rule),
  );
}

function permissionActions(permission, detailed, rule) {
  const id = permission.id;
  if (typeof id !== "string" || !id) return null;
  const key = `perm:${id}`;
  const busy = isInflight(key);
  // Never approve a request the operator cannot see.
  const blind = busy || !detailed;
  const reply = (response) =>
    runControl(
      key,
      "respond",
      { request_id: id, response },
      {
        busy: "Answering…",
        done: () =>
          response === "always" && rule?.patterns.length
            ? `Allowed, and saved for this project: ${rule.patterns.join(", ")}.`
            : PERMISSION_DONE[response],
      },
    );
  const always = h("button", { type: "button", class: "button", disabled: blind, text: "Always allow" });
  confirmable(always, "Confirm always allow", () => reply("always"));
  return h(
    "div",
    { class: "actions" },
    h("button", {
      type: "button",
      class: "button primary",
      disabled: blind,
      text: "Allow once",
      onclick: () => reply("once"),
    }),
    always,
    h("button", {
      type: "button",
      class: "button",
      dataset: { tone: "fail" },
      disabled: busy,
      text: "Reject",
      onclick: () => reply("reject"),
    }),
  );
}

// The controller lists root requests before child ones, so a new request can
// land above the one being read. Blocks keep the order in which they were
// first seen, keep their DOM nodes, and ignore clicks for a moment whenever
// one appears or moves, so a click meant for one never answers another.
function permissionNodes(permissions, run) {
  const detail = state.detail;
  for (const permission of permissions) {
    if (!detail.permissionOrder.has(permission.id)) {
      detail.permissionOrder.set(permission.id, detail.permissionOrder.size);
    }
  }
  const ordered = [...permissions].sort((a, b) => detail.permissionOrder.get(a.id) - detail.permissionOrder.get(b.id));
  const previous = view.permissionNodes;
  view.permissionNodes = new Map();
  return ordered.map((permission, index) => {
    const signature = JSON.stringify([permission, isInflight(`perm:${permission.id}`)]);
    const known = previous.get(permission.id);
    const reuse = known?.signature === signature;
    const node = reuse ? known.node : permissionBlock(permission, run);
    if (!reuse || known.index !== index) settle(node);
    view.permissionNodes.set(permission.id, { node, signature, index });
    return node;
  });
}

function settle(node) {
  const buttons = [...node.querySelectorAll(".actions button")].filter((button) => !button.disabled);
  for (const button of buttons) button.disabled = true;
  setTimeout(() => {
    for (const button of buttons) button.disabled = false;
  }, SETTLE_MS);
}

// ---------------------------------------------------------------- question forms

// Pending inputs are OpenCode forms: the agent's question tool, or an MCP
// server's elicitation. Each block keeps its DOM node, and so whatever the
// operator has typed, for as long as the form itself is unchanged.

function buildInputSection() {
  view.inputHeading = h("h3");
  view.inputList = h("div", { class: "inputs" });
  view.inputHint = h("p", { class: "hint" });
  return h(
    "section",
    { class: "notice input-notice", dataset: { tone: "attn" }, hidden: true },
    view.inputHeading,
    view.inputList,
    view.inputHint,
  );
}

function dismissText() {
  return state.snapshot?.dashboard?.dismiss_message ?? "";
}

function sessionLabel(sessionId, run) {
  return sessionId === run.session_id ? "" : `in the subagent session ${sessionId}`;
}

function inputHeadline(input) {
  if (input.kind === "question") return "The agent asks";
  if (input.kind === "mcp-elicitation") {
    return input.server ? `MCP server ${exact(input.server)} asks` : "An MCP server asks";
  }
  return input.title ? exact(input.title) : "A form is waiting";
}

function sameValue(left, right) {
  if (Array.isArray(left)) {
    // A multiselect answer matches when the compared option is among those chosen.
    return left.some((item) => sameValue(item, right));
  }
  return left === right || (typeof left === "number" && Number(right) === left);
}

function conditionHolds(values, condition) {
  const matches = sameValue(values[condition.key], condition.value);
  return condition.op === "neq" ? !matches : matches;
}

function textArea(props) {
  return h("textarea", { class: "message input-text", rows: 2, spellcheck: "true", ...props });
}

function choiceRow(input, label, description) {
  return h(
    "label",
    { class: "choice" },
    input,
    h(
      "span",
      { class: "choice-text" },
      h("span", { text: label }),
      description ? h("span", { class: "choice-note", text: description }) : null,
    ),
  );
}

// One field: its controls and a reader that returns the answer, or
// undefined while the field is unanswered.
function fieldControl(input, field, index, onChange) {
  const name = `${input.id}:${index}`;
  const body = [];
  let read;
  const options = Array.isArray(field.options) ? field.options : [];
  const common = { oninput: onChange, onchange: onChange };

  if (field.type === "string" && options.length) {
    const radios = options.map((option) => {
      const radio = h("input", { type: "radio", name, ...common });
      radio.checked = field.default === option.value;
      radio.dataset.value = option.value;
      body.push(choiceRow(radio, exact(option.label), option.description ? exact(option.description) : ""));
      return radio;
    });
    let other = null;
    let otherText = null;
    if (field.custom) {
      other = h("input", { type: "radio", name, ...common });
      otherText = h("input", {
        type: "text",
        class: "input-line",
        "aria-label": "Your own answer",
        placeholder: "Your own answer",
        oninput: () => {
          other.checked = otherText.value.trim() !== "" || other.checked;
          onChange();
        },
      });
      if (typeof field.default === "string" && !options.some((option) => option.value === field.default)) {
        other.checked = true;
        otherText.value = field.default;
      }
      body.push(h("label", { class: "choice other" }, other, h("span", { text: "Other" }), otherText));
    }
    read = () => {
      if (other?.checked) return otherText.value.trim() ? otherText.value : undefined;
      return radios.find((radio) => radio.checked)?.dataset.value;
    };
  } else if (field.type === "string") {
    const text = textArea({ placeholder: field.placeholder ?? "", "aria-label": field.title ?? field.key, ...common });
    if (typeof field.default === "string") text.value = field.default;
    body.push(text);
    read = () => (text.value.trim() ? text.value : undefined);
  } else if (field.type === "multiselect") {
    const defaults = Array.isArray(field.default) ? field.default : [];
    const boxes = options.map((option) => {
      const box = h("input", { type: "checkbox", ...common });
      box.checked = defaults.includes(option.value);
      box.dataset.value = option.value;
      body.push(choiceRow(box, exact(option.label), option.description ? exact(option.description) : ""));
      return box;
    });
    let extra = null;
    if (field.custom) {
      extra = textArea({
        rows: 1,
        placeholder: "Your own answers, one per line",
        "aria-label": "Your own answers, one per line",
        ...common,
      });
      body.push(extra);
    }
    read = () => {
      const chosen = boxes.filter((box) => box.checked).map((box) => box.dataset.value);
      const own = extra
        ? extra.value
            .split("\n")
            .map((line) => line.trim())
            .filter(Boolean)
        : [];
      const all = [...chosen, ...own];
      return all.length ? all : undefined;
    };
  } else if (field.type === "boolean") {
    const yes = h("input", { type: "radio", name, ...common });
    const no = h("input", { type: "radio", name, ...common });
    yes.checked = field.default === true;
    no.checked = field.default === false;
    body.push(h("div", { class: "choice-pair" }, choiceRow(yes, "Yes"), choiceRow(no, "No")));
    read = () => {
      if (yes.checked) return true;
      return no.checked ? false : undefined;
    };
  } else if (field.type === "integer" || field.type === "number") {
    const numeric = h("input", {
      type: "number",
      class: "input-line input-number",
      step: field.type === "integer" ? "1" : "any",
      min: typeof field.minimum === "number" ? field.minimum : null,
      max: typeof field.maximum === "number" ? field.maximum : null,
      "aria-label": field.title ?? field.key,
      ...common,
    });
    if (typeof field.default === "number") numeric.value = String(field.default);
    body.push(numeric);
    read = () => {
      if (!numeric.value.trim()) return undefined;
      const value = Number(numeric.value);
      return Number.isFinite(value) ? value : undefined;
    };
  } else if (field.type === "external") {
    // Shown as text only: an operator should see exactly where it leads
    // and open it deliberately, in a browser they trust.
    const secure = /^https:\/\//i.test(field.url);
    body.push(
      h(
        "div",
        { class: "input-url" },
        h("code", { class: secure ? null : "warn", text: exact(field.url) }),
        copyButton(field.url, "address"),
      ),
      h("p", {
        class: "choice-note",
        text: secure
          ? "Open it yourself if you trust it; nothing here opens it for you."
          : "This address is not HTTPS. Open it only if you are sure where it leads.",
      }),
    );
    const done = h("input", { type: "checkbox", ...common });
    body.push(choiceRow(done, "Done: I have finished this step"));
    read = () => (done.checked ? true : undefined);
  } else {
    body.push(
      h("p", { class: "choice-note", text: `This field type (${exact(String(field.type))}) cannot be answered here.` }),
    );
    read = () => undefined;
  }

  const head = [h("span", { class: "q-title", text: exact(field.title || field.key) })];
  if (field.type === "multiselect") head.push(h("span", { class: "q-mode", text: "choose any" }));
  if (field.required) head.push(h("span", { class: "q-mode", text: "required" }));
  const wrap = h(
    "fieldset",
    { class: "q" },
    h("legend", { class: "q-head" }, head),
    field.description ? h("p", { class: "q-text", text: exact(field.description) }) : null,
    body,
  );
  return { field, wrap, read };
}

function inputBlock(input, run) {
  const id = input.id;
  const key = `input:${id}`;
  const known = Array.isArray(input.fields);
  let settleUntil = 0;
  const note = h("p", { class: "input-note" });
  const send = h("button", { type: "button", class: "button primary", text: "Send answer" });
  const dismiss = h("button", { type: "button", class: "button", text: "Dismiss", title: dismissText() || null });
  const controls = [];

  // Fields with `when` conditions follow the answers given before them.
  const evaluate = () => {
    const values = {};
    const missing = [];
    for (const control of controls) {
      const conditions = Array.isArray(control.field.when) ? control.field.when : [];
      const visible = conditions.every((condition) => conditionHolds(values, condition));
      control.wrap.hidden = !visible;
      if (!visible) continue;
      const value = control.read();
      if (value === undefined) {
        // OpenCode refuses any answer that leaves an external step unconfirmed.
        if (control.field.required || control.field.type === "external") {
          missing.push(tidy(control.field.title || control.field.key));
        }
      } else {
        values[control.field.key] = value;
      }
    }
    return { values, missing };
  };

  const sync = () => {
    const busy = isInflight(key);
    const settling = Date.now() < settleUntil;
    const { values, missing } = evaluate();
    const answered = Object.keys(values).length;
    send.disabled = busy || settling || !known || answered === 0 || missing.length > 0;
    send.textContent = busy ? "Sending…" : "Send answer";
    dismiss.disabled = busy || settling;
    let reason = "";
    if (known && missing.length) reason = `Still needed: ${missing.join(", ")}.`;
    else if (known && !answered && controls.length) reason = "Choose or type an answer to send it.";
    note.textContent = reason;
  };

  if (known) {
    input.fields.forEach((field, index) => {
      if (field.hidden) return;
      controls.push(fieldControl(input, field, index, sync));
    });
  }

  send.addEventListener("click", () => {
    if (send.disabled) return;
    const { values } = evaluate();
    runControl(
      key,
      "answer",
      { input_id: id, answers: values },
      { busy: "Sending the answer…", done: () => "Answer sent; the agent carries on with it." },
    );
  });
  confirmable(dismiss, "Confirm dismiss", () =>
    runControl(
      key,
      "answer",
      { input_id: id, dismiss: true },
      { busy: "Dismissing…", done: () => "Dismissed; the agent was told to assume and carry on." },
    ),
  );

  const where = h("span", { class: "input-where", text: sessionLabel(input.session_id, run) });
  const node = h(
    "div",
    { class: "input" },
    h("p", { class: "input-head" }, h("strong", { text: inputHeadline(input) }), where),
    input.kind === "mcp-elicitation" && input.message ? h("p", { class: "q-text", text: exact(input.message) }) : null,
    known
      ? controls.map((control) => control.wrap)
      : h("p", {
          class: "hint",
          text:
            "Only this question's ID survived the last service restart. Its fields appear when the service " +
            "next checks this run; until then it can only be dismissed.",
        }),
    input.truncated
      ? h("p", {
          class: "hint",
          text: "Some of this form was too large to show. Answer what is here, or dismiss it.",
        })
      : null,
    known && !controls.length ? h("p", { class: "hint", text: "This form has nothing to fill in." }) : null,
    h("div", { class: "actions" }, known ? send : null, dismiss, note),
  );

  const settle = () => {
    settleUntil = Date.now() + SETTLE_MS;
    sync();
    setTimeout(sync, SETTLE_MS + 20);
  };
  return { node, sync, settle };
}

// Same rules as permission blocks: first-seen order, kept nodes, and a short
// pause on the buttons whenever a block appears or moves.
function renderInputs() {
  const detail = state.detail;
  const { run, inputs } = detail;
  for (const input of inputs) {
    if (!detail.inputOrder.has(input.id)) detail.inputOrder.set(input.id, detail.inputOrder.size);
  }
  const ordered = [...inputs].sort((a, b) => detail.inputOrder.get(a.id) - detail.inputOrder.get(b.id));
  const previous = view.inputNodes;
  view.inputNodes = new Map();
  const nodes = ordered.map((input, index) => {
    const signature = JSON.stringify([input, run.session_id]);
    const known = previous.get(input.id);
    const reuse = known?.signature === signature;
    const block = reuse ? known.block : inputBlock(input, run);
    if (!reuse || known.index !== index) block.settle();
    else block.sync();
    view.inputNodes.set(input.id, { block, signature, index });
    return block.node;
  });

  view.inputs.hidden = nodes.length === 0;
  view.inputHeading.hidden = nodes.length < 2;
  view.inputHeading.textContent = `${nodes.length} questions are waiting`;
  const told = dismissText();
  view.inputHint.textContent = told ? `Dismiss tells the agent: ‘${told}’` : "";
  // Move nodes only when the order changes, so a focused field keeps focus.
  nodes.forEach((node, index) => {
    const current = view.inputList.children[index];
    if (current !== node) view.inputList.insertBefore(node, current ?? null);
  });
  while (view.inputList.children.length > nodes.length) view.inputList.lastElementChild.remove();
}

function renderNotices() {
  const { run, permissions, inputs, activity } = state.detail;
  // Only for a service whose OpenCode reports no question forms: otherwise
  // the question is answered in its own form below.
  const question = run.phase === "running" && !inputs.length && pendingQuestion(activity);
  // Rebuilding only on change keeps an armed "Always allow" armed while the
  // run keeps streaming activity.
  const signature = JSON.stringify([
    permissions,
    permissions.map((permission) => isInflight(`perm:${permission.id}`)),
    question,
    run.error,
    run.warning,
  ]);
  if (signature === view.noticeSignature) return;
  view.noticeSignature = signature;

  view.permissions.replaceChildren(
    ...(permissions.length
      ? [
          h(
            "section",
            { class: "notice", dataset: { tone: "attn" } },
            h("h3", {
              text:
                permissions.length === 1
                  ? "The agent asks for permission"
                  : `The agent asks for ${permissions.length} permissions`,
            }),
            permissionNodes(permissions, run),
          ),
        ]
      : []),
  );

  const notices = [];
  if (question) {
    notices.push(
      h(
        "section",
        { class: "notice", dataset: { tone: "attn" } },
        h("h3", { text: "Waiting on an interactive question" }),
        h("p", {
          text:
            "The agent asked through OpenCode's question tool, but OpenCode has not reported the question " +
            "itself, so it cannot be answered here. Reply with Interrupt: it stops the question and sends " +
            "your answer as the next instruction.",
        }),
        h(
          "div",
          { class: "actions" },
          h("button", { type: "button", class: "button", text: "Reply with interrupt", onclick: replyToQuestion }),
        ),
      ),
    );
  }
  if (run.error) {
    notices.push(
      h(
        "section",
        { class: "notice", dataset: { tone: "fail" } },
        h("h3", { text: "Error" }),
        h("pre", { text: run.error }),
        run.phase === "failed"
          ? h("p", {
              class: "hint",
              text: "You can continue this run below: send it a message, after choosing another model if this one is the problem.",
            })
          : null,
      ),
    );
  }
  if (run.warning) {
    notices.push(
      h(
        "section",
        { class: "notice", dataset: { tone: "attn" } },
        h("h3", { text: "Warning" }),
        h("pre", { text: run.warning }),
      ),
    );
  }
  view.notices.replaceChildren(...notices);
}

function toolTone(status) {
  if (status === "error") return "fail";
  if (status === "running" || status === "pending" || status === "streaming") return "run";
  return null;
}

function eventRows(activity) {
  // Tool calls report several statuses; show one row per call with the latest.
  const rows = [];
  const byCall = new Map();
  for (const entry of activity) {
    const data = entry.data ?? {};
    if (entry.type === "tool" && data.call_id) {
      const existing = byCall.get(data.call_id);
      if (existing) {
        existing.status = data.status;
        existing.at = entry.at;
        continue;
      }
      const row = { kind: data.tool ?? "tool", status: data.status, at: entry.at, tool: true };
      byCall.set(data.call_id, row);
      rows.push(row);
      continue;
    }
    let kind = entry.type;
    let text;
    if (entry.type === "message.assistant") {
      kind = data.updated ? "assistant (edit)" : "assistant";
      text = data.text ?? "";
    } else if (entry.type === "permission.created") {
      kind = "permission";
      text = display(data.action ?? data.id ?? "");
    } else if (entry.type === "input.requested") {
      kind = "question";
      text = `${data.kind === "question" ? "asked" : `${data.kind ?? "form"} opened`} · ${data.id ?? ""}`;
    } else if (entry.type === "input.resolved") {
      kind = "question";
      text = `${INPUT_OUTCOME[data.outcome] ?? data.outcome ?? "settled"} · ${data.id ?? ""}`;
    } else if (entry.type === "run.started") {
      kind = "started";
      text = `${data.agent ?? "agent"} on ${data.model ?? "default model"}`;
    } else if (entry.type === "child.created") {
      kind = "subagent";
      text = `started · ${data.session_id ?? ""}`;
    } else if (entry.type === "child.ended") {
      kind = "subagent";
      const outcome = CHILD_STATUS[data.status]?.label.toLowerCase() ?? data.status ?? "ended";
      text = `${data.agent ?? "subagent"} ${outcome}`;
    } else if (entry.type === "subagents.changed") {
      kind = "subagents";
      text = `set to ${subagentText(data.subagents)}`;
    } else {
      text = entry.data === undefined ? "" : display(entry.data);
    }
    rows.push({ kind, text, at: entry.at });
  }
  return rows;
}

function eventItem(row) {
  let body;
  if (row.tool) {
    body = h("span", { class: "event-text", text: row.status ?? "" });
  } else if (row.text.length > LONG_TEXT) {
    body = h(
      "span",
      { class: "event-text" },
      h("details", {}, h("summary", { text: `${row.text.slice(0, LONG_TEXT).replace(/\s+/g, " ")}…` }), row.text),
    );
  } else {
    body = h("span", { class: "event-text", text: row.text });
  }
  return h(
    "li",
    { class: "event", dataset: row.tool && toolTone(row.status) ? { tone: toolTone(row.status) } : null },
    h("time", { text: clockFormat.format(row.at * 1000), title: dateFormat.format(row.at * 1000) }),
    h("span", { class: "event-kind", text: row.kind, title: row.kind }),
    body,
  );
}

function stuckToBottom(el) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < 24;
}

function renderTimeline() {
  const { activity, gap, cursor } = state.detail;
  const follow = stuckToBottom(view.timeline);
  const openTexts = new Set(
    [...view.timeline.querySelectorAll("details[open]")].map((node) => node.closest(".event")?.dataset.at),
  );
  const items = eventRows(activity).map((row) => {
    const item = eventItem(row);
    item.dataset.at = String(row.at);
    if (openTexts.has(item.dataset.at)) item.querySelector("details")?.setAttribute("open", "");
    return item;
  });
  if (!items.length) {
    items.push(h("li", { class: "event" }, h("span", { class: "event-text", text: "No activity yet." })));
  }
  view.timeline.replaceChildren(...items);
  if (follow) view.timeline.scrollTop = view.timeline.scrollHeight;
  view.activityNote.textContent = gap
    ? `${plural(cursor, "event", "events")}; older ones were evicted`
    : plural(cursor, "event", "events");
}

// The final reply of a run that has stopped, or all that it wrote.
function shownOutput() {
  const { output, replyOffset, whole, run } = state.detail;
  const from = replyOffset === null ? -1 : unitsOf(output.text, replyOffset - output.start);
  const hasReply = !LIVE.has(run.phase) && from > 0 && from < output.text.length;
  return { hasReply, text: hasReply && !whole ? output.text.slice(from) : output.text };
}

function outputTitle(phase, hasReply) {
  if (LIVE.has(phase)) return "Written so far";
  if (hasReply && state.detail.whole) return "Everything it wrote";
  // The last turn wrote nothing, so this is from the one before.
  if (state.detail.run.flags?.includes("empty_reply")) return "Earlier reply";
  if (phase === "completed") return "Result";
  return "Last thing it wrote";
}

function toggleWhole() {
  state.detail.whole = !state.detail.whole;
  renderOutput();
  view.output.scrollTop = 0;
}

function renderOutput() {
  const { output, run, whole } = state.detail;
  const { hasReply, text } = shownOutput();
  const live = LIVE.has(run.phase);
  view.output.parentElement.hidden = !text && run.phase !== "running";
  view.outputHead.textContent = outputTitle(run.phase, hasReply);
  view.whole.hidden = !hasReply;
  view.whole.textContent = whole ? "Show the final reply only" : "Show everything it wrote";
  view.copyOutput.hidden = !text;
  const loaded = charCount(output.text);
  const partial = loaded < output.total && (whole || !hasReply);
  view.outputNote.textContent = partial ? `the last ${numberFormat.format(loaded)} characters` : "";
  view.earlier.hidden = !partial || output.start <= 0 || state.detail.earlierGone;
  view.earlier.disabled = state.detail.earlierBusy;
  // Left alone while unchanged, so that a selection in it survives.
  if (view.shownText === text) return;
  const follow = live && (view.shownText === null || stuckToBottom(view.output));
  view.shownText = text;
  view.output.replaceChildren(...replyNodes(text));
  if (follow) view.output.scrollTop = view.output.scrollHeight;
}

async function loadEarlier() {
  const detail = state.detail;
  if (!detail || detail.earlierBusy || detail.output.start <= 0) return;
  const runId = detail.runId;
  detail.earlierBusy = true;
  renderOutput();
  const want = Math.min(OUTPUT_PAGE, detail.output.start);
  const offset = detail.output.start - want;
  try {
    const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/output?offset=${offset}&limit=${want}`, {
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const page = await response.json();
    if (state.detail !== detail) return;
    const output = detail.output;
    if (page.offset >= output.start) {
      detail.earlierGone = true;
    } else {
      output.text = page.output_text.slice(0, unitsOf(page.output_text, output.start - page.offset)) + output.text;
      output.start = page.offset;
      if (page.earlier_output_expired) detail.earlierGone = true;
    }
  } catch {
    // Leave the button available for another attempt.
  } finally {
    detail.earlierBusy = false;
    if (state.detail === detail) renderOutput();
  }
}

function childStatus(child, run) {
  // A stopped run is not polled again, so a child it last saw working may since have stopped.
  if (child.status === "running" && !LIVE.has(run.phase)) return { label: "Last seen working", tone: "idle" };
  return CHILD_STATUS[child.status] ?? { label: child.status, tone: "idle" };
}

function childSpan(child) {
  if (!child.created_at) return null;
  const end = child.status === "running" ? now() : (child.updated_at ?? child.created_at);
  return duration(end - child.created_at);
}

// Fetch an open child's report when it is first opened or the child has moved on.
// A failure is retried no sooner than CHILD_RETRY_MS, so an error cannot loop.
async function loadChildReport(runId, child) {
  const key = child.session_id;
  const cached = state.childReports.get(key);
  if (cached?.busy) return;
  if (cached) {
    const age = Date.now() - cached.fetchedAt;
    if (cached.error ? age < CHILD_RETRY_MS : cached.updated === child.updated_at || age < CHILD_REFRESH_MS) return;
  }
  state.childReports.set(key, { ...cached, busy: true });
  let entry;
  try {
    const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/children/${encodeURIComponent(key)}`, {
      cache: "no-store",
    });
    if (response.status === 401) {
      showSignedOut();
      return;
    }
    const body = await response.json().catch(() => ({}));
    if (response.status === 404) throw new Error("OpenCode no longer has this session.");
    if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
    entry = { text: body.text, truncated: body.truncated, tools: body.tools ?? [], error: null };
  } catch (error) {
    entry = { ...cached, error: error.message };
  } finally {
    const done = { ...entry, busy: false, updated: child.updated_at, fetchedAt: Date.now() };
    state.childReports.set(key, done);
  }
  if (state.detail?.runId === runId) renderChildren();
}

function childReportNodes(child) {
  const report = state.childReports.get(child.session_id);
  if (!report || (report.busy && report.text === undefined && !report.error)) {
    return [h("p", { class: "note", text: "Loading the latest report…" })];
  }
  const nodes = [];
  if (report.error) {
    nodes.push(h("p", { class: "note", dataset: { tone: "fail" }, text: `Could not load: ${report.error}` }));
  }
  if (report.text !== undefined) {
    nodes.push(
      h("pre", {
        class: "output child-report",
        tabindex: "0",
        "aria-label": "Latest report",
        text: report.truncated ? `[earlier text not shown]\n${report.text}` : report.text,
      }),
    );
  }
  if (report.tools?.length) {
    nodes.push(
      h(
        "ul",
        { class: "child-tools", "aria-label": "Recent tool calls" },
        report.tools.map((tool) =>
          h(
            "li",
            { dataset: toolTone(tool.status) ? { tone: toolTone(tool.status) } : null },
            `${tool.tool ?? "tool"} · ${tool.status ?? ""}`,
          ),
        ),
      ),
    );
  }
  return nodes;
}

// One node per child, kept across renders so focus, scroll and open state survive.
function childNode(child) {
  const key = child.session_id;
  let node = view.childNodes.get(key);
  if (node) return node;
  node = {
    dot: dot("idle"),
    agent: h("span", { class: "child-agent" }),
    title: h("span", { class: "child-title" }),
    meta: h("span", { class: "child-meta" }),
    report: h("div", { class: "child-report-slot" }),
    reportSignature: null,
  };
  node.details = h(
    "details",
    {
      ontoggle: () => {
        const open = node.details.open;
        if (open === state.openChildren.has(key)) return;
        if (open) state.openChildren.add(key);
        else state.openChildren.delete(key);
        if (state.detail) renderChildren();
      },
    },
    h("summary", { class: "child-summary" }, node.dot, node.agent, node.title, node.meta),
    h(
      "div",
      { class: "child-body" },
      h("p", { class: "child-session" }, key, copyButton(key, "child session ID")),
      node.report,
    ),
  );
  node.item = h("li", { class: "child" }, node.details);
  view.childNodes.set(key, node);
  return node;
}

function updateChildNode(node, child, run) {
  const status = childStatus(child, run);
  const depth = Math.min(child.depth ?? 1, MAX_CHILD_DEPTH);
  node.item.dataset.depth = String(depth);
  node.item.dataset.tone = status.tone;
  node.item.setAttribute("aria-level", String(child.depth ?? 1));
  node.dot.dataset.tone = status.tone;
  node.agent.textContent = child.agent ?? "subagent";
  node.title.textContent = child.title || child.session_id;
  node.title.title = child.title || "";
  const meta = [status.label, child.model ? shortModel(child.model) : null, childSpan(child)];
  if (child.usage && child.usage.total > 0) meta.push(`${compact(child.usage.fresh)} tokens`);
  node.meta.textContent = meta.filter(Boolean).join(" · ");
  const open = state.openChildren.has(child.session_id);
  if (node.details.open !== open) node.details.open = open;
  if (!open) return;
  const report = state.childReports.get(child.session_id);
  const signature = report ? `${report.fetchedAt}:${report.busy}:${report.error}` : "none";
  if (signature !== node.reportSignature) {
    node.reportSignature = signature;
    node.report.replaceChildren(...childReportNodes(child));
  }
  loadChildReport(run.run_id, child);
}

function renderChildren() {
  const { children, run } = state.detail;
  if (!children.length) {
    view.children.replaceChildren();
    view.childNodes.clear();
    return;
  }
  const working = children.filter((child) => child.status === "running").length;
  const count = LIVE.has(run.phase) && working ? `${children.length} · ${working} working` : String(children.length);
  if (!view.childList) {
    view.childCount = h("span", { class: "note" });
    view.childList = h("ol", { class: "children", "aria-label": "Subagents started by this run" });
  }
  if (!view.children.contains(view.childList)) {
    view.children.replaceChildren(
      h("h3", { class: "block-head" }, h("span", { text: "Subagents" }), view.childCount),
      view.childList,
    );
  }
  view.childCount.textContent = count;
  const wanted = children.map((child) => {
    const node = childNode(child);
    updateChildNode(node, child, run);
    return node.item;
  });
  const keep = new Set(children.map((child) => child.session_id));
  for (const key of view.childNodes.keys()) {
    if (!keep.has(key)) view.childNodes.delete(key);
  }
  // Move nodes only when the order changed: moving a node drops its focus.
  const current = [...view.childList.children];
  if (current.length !== wanted.length || current.some((item, index) => item !== wanted[index])) {
    view.childList.replaceChildren(...wanted);
  }
}

// ---------------------------------------------------------------- controls

function isInflight(key) {
  return state.inflight.has(`${state.detail?.runId}:${key}`);
}

class ControlError extends Error {}

// Problems a finished run's status does not show; see docs/runs.md.
const FLAG_LABELS = {
  empty_reply: {
    label: "empty reply",
    title: "The final reply has no text. Ask the agent for its report.",
  },
  handoff_reply: {
    label: "hand-over reply",
    title: "The final reply is a hand-over note, not the result. Ask the agent to finish and deliver.",
  },
  compaction_loop: {
    label: "compaction loop",
    title: "The run compacted its history repeatedly within a few steps.",
  },
};

async function post(runId, action, body) {
  return postTo(`/api/runs/${encodeURIComponent(runId)}/${action}`, body);
}

async function postTo(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  if (response.status === 401) {
    showSignedOut();
    throw new ControlError("This browser is no longer signed in.");
  }
  const text = await response.text();
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    // Guard refusals are plain text.
    payload = { error: text.trim() };
  }
  if (!response.ok || payload.ok === false) {
    throw new ControlError(
      payload.error || REFUSED_STATUS[payload.status] || `The service answered HTTP ${response.status}.`,
    );
  }
  return payload;
}

// Said next to the control that was used: those that end a run are at the top.
function setStatus(key, text, tone) {
  const line = ["cancel", "delete"].includes(key) ? view.headStatus : view.controlStatus;
  line.textContent = text;
  line.dataset.tone = tone;
}

// One control per key and run at a time; the outcome lands in the status line.
async function runControl(key, action, body, messages) {
  const runId = state.selectedId;
  const token = `${runId}:${key}`;
  if (!runId || state.inflight.has(token)) return;
  state.inflight.add(token);
  setStatus(key, messages.busy, "run");
  refreshControls();
  try {
    const result = await post(runId, action, body);
    const text = messages.done(result, runId);
    if (state.selectedId === runId) setStatus(key, text, "done");
  } catch (error) {
    if (state.selectedId === runId && view.controlStatus) {
      setStatus(
        key,
        error instanceof ControlError ? error.message : `Could not reach the service (${error.message}).`,
        "fail",
      );
    }
  } finally {
    state.inflight.delete(token);
    if (state.selectedId === runId && state.detail) {
      refreshControls();
      loadDetail();
    }
  }
}

function refreshControls() {
  if (!state.detail) return;
  renderNotices();
  renderInputs();
  renderControls();
}

// A two-step button for actions that are hard to take back.
function confirmable(button, armedLabel, onConfirm) {
  const idleLabel = button.textContent;
  let timer = 0;
  const disarm = () => {
    clearTimeout(timer);
    delete button.dataset.armed;
    button.textContent = idleLabel;
  };
  button.addEventListener("click", () => {
    if (button.dataset.armed) {
      disarm();
      onConfirm();
      return;
    }
    button.dataset.armed = "true";
    button.textContent = armedLabel;
    timer = setTimeout(disarm, ARM_MS);
  });
  button.addEventListener("blur", disarm);
  return button;
}

function buildControls() {
  const runId = state.detail.runId;
  view.controlStatus = h("span", { class: "note", role: "status" });

  view.message = h("textarea", {
    class: "message",
    rows: 3,
    maxlength: MAX_MESSAGE_CHARS,
    placeholder: "Ask for more, correct it or give it something else to do",
    "aria-label": "Message to the agent",
    spellcheck: "true",
    oninput: () => {
      state.drafts.set(runId, view.message.value);
      renderControls();
    },
    onkeydown: (event) => {
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        sendMessage();
      }
    },
  });
  view.message.value = state.drafts.get(runId) ?? "";

  view.deliveryInputs = new Map();
  const options = Object.entries(DELIVERY).map(([value, info]) => {
    const input = h("input", {
      type: "radio",
      name: "delivery",
      value,
      onchange: () => {
        state.delivery = value;
        renderControls();
      },
    });
    view.deliveryInputs.set(value, input);
    return h("label", {}, input, info.label);
  });
  view.deliveryHint = h("span", { class: "delivery-hint" });
  view.send = h("button", { type: "button", class: "button primary", text: "Send", onclick: sendMessage });
  view.composerNote = h("p", { class: "composer-note" });
  view.composer = h(
    "div",
    { class: "composer" },
    view.composerNote,
    view.message,
    h(
      "div",
      { class: "composer-bar" },
      h("fieldset", { class: "segmented" }, h("legend", { class: "visually-hidden", text: "Delivery" }), options),
      view.deliveryHint,
      view.send,
    ),
  );

  view.modelSelect = h("select", {
    "aria-label": "Model for the next turn",
    onchange: renderControls,
    // Asked for only when wanted: OpenCode may have to be started for it.
    onfocus: () => loadModels().then(renderControls, () => {}),
  });
  view.switchModel = h("button", { type: "button", class: "button", text: "Switch", onclick: switchModel });
  view.cancel = confirmable(
    h("button", { type: "button", class: "button", dataset: { tone: "fail" }, text: "Cancel run" }),
    "Confirm cancel",
    cancelRun,
  );
  view.deleteRun = confirmable(
    h("button", {
      type: "button",
      class: "button",
      dataset: { tone: "fail" },
      text: "Delete run",
      title: "Deletes the run's OpenCode sessions, subagents included, and its record. Cannot be undone.",
    }),
    "Confirm delete",
    deleteRun,
  );
  view.subagentSelect = h("select", { "aria-label": "Subagents this run may start", onchange: renderControls });
  view.applySubagents = h("button", { type: "button", class: "button", text: "Apply", onclick: setSubagents });
  view.subagentField = h(
    "div",
    { class: "field" },
    h("label", { class: "field-label" }, "Subagents", view.subagentSelect),
    view.applySubagents,
  );
  view.modelField = h(
    "div",
    { class: "field" },
    h("label", { class: "field-label" }, "Model", view.modelSelect),
    view.switchModel,
  );
  view.endActions = h("div", { class: "end-actions" }, view.cancel, view.deleteRun);
  view.controlRow = h("div", { class: "control-row" }, view.modelField, view.subagentField);

  view.control = h(
    "section",
    { class: "block control" },
    h("h3", { class: "block-head" }, h("span", { text: "Message the agent" }), view.controlStatus),
    view.composer,
    view.controlRow,
  );
  return view.control;
}

function syncModelOptions(run) {
  const policy = state.snapshot?.service?.model_policy ?? {};
  const current = run.model ?? "";
  // A run stays with the program it started in.
  const codex = current.startsWith("codex/");
  const offered = new Set([...(policy.allowed_models ?? []), ...state.models.map((item) => item.model)]);
  const choices = [...offered].filter((model) => model.startsWith("codex/") === codex);
  const signature = JSON.stringify([choices, current]);
  if (view.modelSelect.dataset.signature === signature) return;
  const chosen = view.modelSelect.value;
  view.modelSelect.dataset.signature = signature;
  const groups = new Map();
  for (const model of [...(current && !offered.has(current) ? [current] : []), ...choices].sort()) {
    const provider = model.slice(0, model.indexOf("/"));
    if (!groups.has(provider)) groups.set(provider, []);
    groups.get(provider).push(h("option", { value: model, text: shortModel(model) }));
  }
  view.modelSelect.replaceChildren(...[...groups].map(([label, options]) => h("optgroup", { label }, options)));
  view.modelSelect.value = chosen && offered.has(chosen) ? chosen : current;
}

function syncSubagentOptions(run) {
  const current = run.subagents ?? "inherit";
  const signature = JSON.stringify(current);
  if (view.subagentSelect.dataset.signature === signature) return;
  view.subagentSelect.dataset.signature = signature;
  const choices = SUBAGENT_CHOICES.map(([value, label]) => h("option", { value, text: label }));
  if (Array.isArray(current)) {
    // A list of names is set through the MCP tool; show it, offer the modes.
    choices.unshift(h("option", { value: "", disabled: true, text: `Only ${current.join(", ")}` }));
  }
  view.subagentSelect.replaceChildren(...choices);
  view.subagentSelect.value = Array.isArray(current) ? "" : current;
}

function renderControls() {
  const detail = state.detail;
  if (!detail || !view.control) return;
  const { run, permissions, inputs } = detail;
  const stopped = STOPPED.has(run.phase) || run.cancel_requested || run.pruning;
  const live = run.phase === "running";
  const blocked = permissions.length > 0 || inputs.length > 0;
  let blocker = "";
  if (permissions.length) blocker = "Answer the pending permission";
  else if (inputs.length) blocker = "Answer or dismiss the question";

  // Composer
  view.composer.hidden = stopped;
  if (!live && state.delivery !== "queue") state.delivery = "queue";
  for (const [value, input] of view.deliveryInputs) {
    input.disabled = value !== "queue" && !live;
    input.checked = value === state.delivery;
  }
  view.deliveryHint.textContent = live ? DELIVERY[state.delivery].hint : "Starts a new turn in this session.";
  view.composerNote.textContent = blocked ? `${blocker} before sending a message.` : "";
  const sending = isInflight("message");
  view.send.disabled = blocked || sending || !view.message.value.trim();
  if (sending) view.send.textContent = "Sending…";
  else view.send.textContent = state.delivery === "interrupt" ? "Interrupt and send" : "Send";

  // Model switch
  syncModelOptions(run);
  const switching = isInflight("model") || run.model_switching;
  const chosen = view.modelSelect.value;
  view.modelField.hidden = stopped;
  view.modelSelect.disabled = switching;
  view.switchModel.disabled = switching || blocked || run.busy || !chosen || chosen === run.model;
  view.switchModel.title = blocked ? `${blocker} first` : "";

  // Cancel
  const cancellable =
    CANCELLABLE.has(run.phase) && !run.pruning && (!run.cancel_requested || run.phase === "cancel_unconfirmed");
  view.cancel.hidden = !cancellable;
  view.cancel.disabled = isInflight("cancel");
  if (!view.cancel.dataset.armed) {
    view.cancel.textContent = run.phase === "cancel_unconfirmed" ? "Retry cancel" : "Cancel run";
  }

  // Subagents
  syncSubagentOptions(run);
  const changingSubagents = isInflight("subagents");
  const wanted = view.subagentSelect.value;
  view.subagentField.hidden = stopped;
  view.subagentSelect.disabled = changingSubagents;
  view.applySubagents.disabled =
    changingSubagents || !wanted || JSON.stringify(wanted) === JSON.stringify(run.subagents ?? "inherit");

  // Delete
  view.deleteRun.hidden = !DELETABLE.has(run.phase) || run.pruning;
  view.deleteRun.disabled = isInflight("delete") || blocked || run.busy;
  view.deleteRun.title = blocked ? `${blocker} first` : view.deleteRun.title;

  view.endActions.hidden = view.cancel.hidden && view.deleteRun.hidden;
  view.controlRow.hidden = view.modelField.hidden && view.subagentField.hidden;
  view.control.hidden = view.composer.hidden && view.controlRow.hidden && !view.controlStatus.textContent;
}

function sendMessage() {
  const detail = state.detail;
  if (!detail || view.send.disabled) return;
  const text = view.message.value;
  const delivery = state.delivery;
  runControl(
    "message",
    "message",
    { message: text, delivery },
    {
      busy: "Sending…",
      done: (_result, runId) => {
        if (state.drafts.get(runId) === text) state.drafts.delete(runId);
        if (state.selectedId === runId && view.message.value === text) view.message.value = "";
        return DELIVERY[delivery].done;
      },
    },
  );
}

function replyToQuestion() {
  state.delivery = "interrupt";
  renderControls();
  view.message.focus();
  view.message.scrollIntoView({ block: "nearest" });
}

function switchModel() {
  const model = view.modelSelect.value;
  if (!model) return;
  runControl(
    "model",
    "model",
    { model },
    { busy: "Switching model…", done: (result) => `Model set to ${shortModel(result.model)} from the next turn.` },
  );
}

function cancelRun() {
  runControl(
    "cancel",
    "cancel",
    {},
    {
      busy: "Cancelling…",
      done: (result) => {
        if (result.status === "cancelled") return "Run cancelled.";
        if (result.status === "cancel_unconfirmed") return "Cancel sent, but OpenCode has not confirmed it yet.";
        if (result.status === "completed" || result.status === "failed") {
          return `Nothing to cancel: the run had already ${result.status === "completed" ? "completed" : "failed"}.`;
        }
        return "Cancel requested.";
      },
    },
  );
}

function setSubagents() {
  const value = view.subagentSelect.value;
  if (!value) return;
  runControl(
    "subagents",
    "subagents",
    { subagents: value },
    {
      busy: "Changing the subagent setting…",
      done: (result) =>
        result.changed === false
          ? "Already set that way."
          : `Subagents: ${subagentText(result.subagents)}, from now on.`,
    },
  );
}

function deleteRun() {
  runControl(
    "delete",
    "delete",
    {},
    {
      busy: "Deleting…",
      done: (result, runId) => {
        const sessions = plural(result.sessions_deleted ?? 0, "OpenCode session", "OpenCode sessions");
        state.notice = `Deleted the run and its ${sessions}.`;
        if (state.selectedId === runId) select(null);
        return "Deleted.";
      },
    },
  );
}

// ---------------------------------------------------------------- keyboard and clock

function onKey(event) {
  if (event.target === els.filter) {
    if (event.key === "Escape") {
      els.filter.value = "";
      state.filter = "";
      els.filter.blur();
      renderRuns();
    }
    return;
  }
  if (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable]")) return;
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.key === "/") {
    event.preventDefault();
    els.filter.focus();
  } else if (event.key === "Escape") {
    select(null);
  } else if (event.key === "j" || event.key === "k") {
    const ids = state.visibleIds;
    if (!ids.length) return;
    const index = ids.indexOf(state.selectedId);
    const step = event.key === "j" ? 1 : -1;
    const next = index < 0 ? 0 : Math.min(ids.length - 1, Math.max(0, index + step));
    select(ids[next]);
    els.groups.querySelector(`[data-run-id="${CSS.escape(ids[next])}"]`)?.scrollIntoView({ block: "nearest" });
  }
}

function tick() {
  for (const node of document.querySelectorAll("[data-since]")) {
    const since = Number(node.dataset.since);
    node.textContent = node.dataset.mode === "ago" ? ago(since) : duration(now() - since);
  }
}

// ---------------------------------------------------------------- settings

const settings = {
  dialog: document.getElementById("settings"),
  form: document.getElementById("settings-form"),
  modelNow: document.getElementById("model-now"),
  modelMissing: document.getElementById("model-missing"),
  filter: document.getElementById("model-filter"),
  list: document.getElementById("model-list"),
  effortField: document.getElementById("effort-field"),
  effort: document.getElementById("effort"),
  limit: document.getElementById("limit-input"),
  limitHint: document.getElementById("limit-hint"),
  facts: document.getElementById("service-facts"),
  status: document.getElementById("settings-status"),
  save: document.getElementById("settings-save"),
  // The model picked in the list, without its effort, and the effort picked
  // for it; null while untouched, so that saving leaves them alone.
  picked: null,
  pickedEffort: null,
};

async function loadModels() {
  if (state.models.length && Date.now() - state.modelsAt < MODELS_FRESH_MS) return;
  const response = await fetch("/api/models", { cache: "no-store" });
  if (response.status === 401) {
    showSignedOut();
    throw new ControlError("This browser is no longer signed in.");
  }
  const body = await response.json();
  if (!body.ok) throw new ControlError(body.error);
  state.models = body.models;
  state.modelsAt = Date.now();
}

function price(model) {
  if (model.free) return "free";
  const { input, output } = model.cost_per_mtok ?? {};
  // Zero without being free: paid for by a subscription, or self-hosted.
  if (!input && !output) return "";
  return `$${input} in, $${output} out`;
}

function currentDefault() {
  return state.snapshot?.service?.model_policy?.default_model ?? "";
}

function renderDefault() {
  const model = currentDefault();
  const offered = !state.models.length || state.models.some((item) => item.model === model.split("#")[0]);
  settings.modelNow.textContent = model;
  settings.modelMissing.hidden = offered;
}

function renderModels() {
  const terms = settings.filter.value.toLowerCase().split(/\s+/).filter(Boolean);
  const chosen = settings.picked ?? currentDefault().split("#")[0];
  const found = state.models.filter((model) => {
    const text = `${model.model} ${model.name ?? ""} ${model.free ? "free" : ""}`.toLowerCase();
    return terms.every((term) => text.includes(term));
  });
  found.sort((a, b) => Number(b.model === chosen) - Number(a.model === chosen));
  const rows = found.slice(0, MODELS_SHOWN).map((model) =>
    h(
      "label",
      { class: "model" },
      h("input", {
        type: "radio",
        name: "default-model",
        value: model.model,
        checked: model.model === chosen,
        onchange: () => {
          settings.picked = model.model;
          settings.pickedEffort = null;
          renderEffort();
        },
      }),
      h("span", { class: "model-name", text: model.name ?? shortModel(model.model) }),
      h("span", { class: "model-price", text: price(model) }),
      h("span", { class: "model-id", text: model.model }),
      h("span", {
        class: "model-price",
        text: model.context_tokens ? `${compact(model.context_tokens)} context` : "",
      }),
    ),
  );
  if (!rows.length) {
    rows.push(h("p", { class: "empty", text: state.models.length ? "No model matches." : "Loading models…" }));
  } else if (found.length > rows.length) {
    rows.push(h("p", { class: "empty", text: `${found.length - rows.length} more: type to narrow the list.` }));
  }
  settings.list.replaceChildren(...rows);
  renderEffort();
}

// The model and effort that saving would make the default.
function chosenModel() {
  const [base, effort = ""] = currentDefault().split("#");
  const model = settings.picked ?? base;
  return [model, settings.pickedEffort ?? (model === base ? effort : "")];
}

function renderEffort() {
  const [model, effort] = chosenModel();
  const variants = [...(state.models.find((item) => item.model === model)?.variants ?? [])];
  // One that is set stays on offer, also when the list does not have it.
  if (effort && !variants.includes(effort)) variants.push(effort);
  settings.effortField.hidden = !variants.length;
  settings.effort.replaceChildren(
    h("option", { value: "", text: "the model's own" }),
    ...variants.map((name) => h("option", { value: name, text: name })),
  );
  settings.effort.value = effort;
}

function renderServiceFacts() {
  const { service, dashboard } = state.snapshot;
  const { opencode } = service;
  let retention = "kept until you delete them";
  if (service.retention_days > 0) {
    retention = `deleted ${plural(service.retention_days, "day", "days")} after their last change`;
    if (service.prune_dry_run) retention += " (trial only: nothing is deleted)";
    else if (!service.retention_task_running) retention += " (but the clean-up has stopped)";
  }
  const rows = [
    ["Address for clients", dashboard?.mcp_url],
    ["OpenCode", opencode.running ? `running, process ${opencode.pid}` : "starts with the first run"],
    ["Finished runs", retention],
    ["Version", dashboard?.version],
    ["Data folder", dashboard?.deployment],
  ].filter(([, value]) => value);
  settings.facts.replaceChildren(
    ...rows.flatMap(([label, value]) => [h("dt", { text: label }), h("dd", { text: value })]),
  );
}

async function openSettings() {
  const capacity = state.snapshot?.service?.capacity;
  if (!capacity) return;
  const ceiling = capacity.limit_ceiling ?? 500;
  settings.picked = null;
  settings.pickedEffort = null;
  settings.filter.value = "";
  renderDefault();
  settings.limit.value = String(capacity.max);
  settings.limit.max = String(ceiling);
  settings.limitHint.textContent =
    `${plural(capacity.occupied, "run is", "runs are")} active now. A lower limit stops none of them; ` +
    "new ones are refused until enough have finished.";
  settings.status.textContent = "";
  renderServiceFacts();
  renderModels();
  settings.dialog.showModal();
  try {
    await loadModels();
    renderDefault();
    renderModels();
  } catch (error) {
    settings.list.replaceChildren(h("p", { class: "empty", text: `The models could not be listed. ${error.message}` }));
  }
}

async function saveSettings(event) {
  event.preventDefault();
  const { capacity } = state.snapshot.service;
  const limit = Number(settings.limit.value);
  const ceiling = Number(settings.limit.max);
  if (!Number.isInteger(limit) || limit < 1 || limit > ceiling) {
    settings.status.textContent = `Enter a whole number of runs from 1 to ${ceiling}.`;
    settings.limit.focus();
    return;
  }
  const model = chosenModel().filter(Boolean).join("#");
  let done = "";
  settings.save.disabled = true;
  settings.status.textContent = "";
  try {
    if (model !== currentDefault()) {
      await postTo("/api/service/model", { default_model: model });
      done = "The default model is saved, but not the number of runs. ";
    }
    if (limit !== capacity.max) await postTo("/api/service/limit", { max_concurrent_runs: limit });
    settings.dialog.close();
  } catch (error) {
    settings.status.textContent = done + (error instanceof Error ? error.message : String(error));
  } finally {
    settings.save.disabled = false;
  }
}

settings.form.addEventListener("submit", saveSettings);
settings.filter.addEventListener("input", renderModels);
settings.effort.addEventListener("change", () => {
  settings.pickedEffort = settings.effort.value;
});
settings.filter.addEventListener("keydown", (event) => {
  // Enter looks for a model; it must not save the form.
  if (event.key === "Enter") event.preventDefault();
});
document.getElementById("settings-cancel").addEventListener("click", () => settings.dialog.close());
document.getElementById("open-settings").addEventListener("click", openSettings);
els.usageToggle.addEventListener("click", () => {
  state.usageOpen = !state.usageOpen;
  writePreference(USAGE_KEY, state.usageOpen);
  renderUsage();
});

// ---------------------------------------------------------------- start

els.filter.addEventListener("input", () => {
  state.filter = els.filter.value.trim();
  if (state.snapshot) renderRuns();
});
document.addEventListener("keydown", onKey);
document.addEventListener("visibilitychange", onVisibility);
window.addEventListener("hashchange", () => applySelection(selectionFromHash()));
setInterval(tick, 5000);
connect();
applySelection(selectionFromHash());
