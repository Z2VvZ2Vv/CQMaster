"use strict";

const $ = (id) => document.getElementById(id);
const states = {
  idle: "Ready", opening: "Opening browser", login: "Waiting for you",
  running: "Running", paused: "Manual control", stopping: "Stopping",
  stopped: "Stopped", done: "Completed", blocked: "Needs attention",
};
const activeStates = new Set(["opening", "login", "running", "paused", "stopping"]);
const dialog = $("mission-dialog");
const deleteDialog = $("delete-dialog");
const missionForm = $("mission-form");
const settingsForm = $("settings-form");
const surface = $("chrome-surface");
let view = "overview";
let browserName = "Browser";
let selected = null;
let editing = null;
let hadKey = false;
let imageId = -1;
let sessions = [];
let settings = {};
let goals = {};
let settingsDraft = false;
let settingsRevision = 0;
let customAddress = "";
let lastSidebar, lastActions;
let requestId = 0;
let api;
let browser = null;
let browserQueue = Promise.resolve();
let pointer = null;
let wheel = null;
let sidebarPreference = null;

function updateSidebar() {
  const manual = view === "sessions" && ["login", "paused"].includes(session()?.state);
  const collapsed = sidebarPreference ?? (manual || document.body.classList.contains("compact"));
  document.body.classList.toggle("collapsed", collapsed);
  $("toggle-sidebar").setAttribute("aria-expanded", String(!collapsed));
}
$("toggle-sidebar").addEventListener("click", () => {
  sidebarPreference = !document.body.classList.contains("collapsed");
  updateSidebar();
});

function resizeWorkspace() {
  const choice = $("display-scale").value;
  const automatic = Math.max(.6, Math.min(1, 2 / window.devicePixelRatio));
  const zoom = choice === "auto" ? automatic : Number(choice);
  document.body.style.zoom = zoom;
  document.documentElement.style.setProperty("--workspace-height", (innerHeight / zoom) + "px");
  document.body.classList.toggle("compact", innerWidth / zoom < 1030);
  document.body.classList.toggle("narrow", innerWidth / zoom < 800);
  updateSidebar();
  $("display-scale").options[0].textContent = "Auto · " + Math.round(100 * automatic) + "%";
}
$("display-scale").addEventListener("change", resizeWorkspace);
window.addEventListener("resize", resizeWorkspace);
resizeWorkspace();

$("reasoning-panel").addEventListener("toggle", () => refresh());
$("open-notes").addEventListener("click", async () => {
  const id = selected;
  const list = $("notes-list");
  list.replaceChildren(node("p", "Loading…"));
  $("notes-dialog").showModal();
  try {
    const notes = await api.lesson_notes(id);
    if (id !== selected) return;
    list.replaceChildren(node("p", notes.length
      ? "Excerpts saved on this PC, newest first. Up to three relevant excerpts are sent with each quiz question."
      : "In Goal mode, visible lesson excerpts will appear here as you read."));
    for (const note of notes.reverse()) {
      const article = node("article");
      article.append(node("strong", note.section || "Lesson"), node("p", note.passage));
      list.append(article);
    }
  } catch {
    list.replaceChildren(node("p", "Could not read the lesson notes."));
  }
});

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function icon(code) {
  const element = node("span", String.fromCodePoint(parseInt(code, 16)), "glyph");
  element.setAttribute("aria-hidden", "true");
  return element;
}

function text(id, value) {
  if ($(id).textContent !== value) $(id).textContent = value;
}

function status(id, value, tone = "") {
  const element = $(id);
  element.textContent = value || "";
  element.hidden = !value;
  if (id !== "notice") element.className = "form-status " + tone;
}

let aiCursorId = null;
let aiCursorRun = 0;
let aiCursorAnimating = false;
let aiCursorQueue = [];
let aiCursorPoint = null;
const reduceCursorMotion = matchMedia("(prefers-reduced-motion: reduce)");

function hideAiCursor() {
  aiCursorRun += 1;
  aiCursorAnimating = false;
  aiCursorQueue = [];
  aiCursorPoint = null;
  const cursor = $("ai-cursor");
  cursor.getAnimations().forEach((animation) => animation.cancel());
  cursor.hidden = true;
}

function cursorPosition(point) {
  const image = $("preview");
  const width = image.clientWidth;
  const height = image.clientHeight;
  const ratio = image.naturalWidth / image.naturalHeight || 8 / 5;
  const contentWidth = Math.min(width, height * ratio);
  const contentHeight = contentWidth / ratio;
  const x = (width - contentWidth) / 2 + contentWidth * point.x;
  const y = (height - contentHeight) / 2 + contentHeight * point.y;
  return `translate3d(${x}px, ${y}px, 0)`;
}

async function animateAiCursor() {
  if (aiCursorAnimating || !aiCursorQueue.length) return;
  aiCursorAnimating = true;
  const run = aiCursorRun;
  const cursor = $("ai-cursor");
  const pulse = cursor.querySelector(".ai-cursor-pulse");
  cursor.hidden = false;
  while (run === aiCursorRun && aiCursorQueue.length) {
    const point = aiCursorQueue.shift();
    const from = cursorPosition(aiCursorPoint || point);
    const to = cursorPosition(point);
    cursor.style.transform = to;
    if (!reduceCursorMotion.matches && from !== to) {
      await cursor.animate([{transform: from}, {transform: to}], {
        duration: point.gesture === "drop" ? 280 : 210, easing: "cubic-bezier(.22,.75,.22,1)"
      }).finished.catch(() => {});
    }
    if (run !== aiCursorRun) return;
    aiCursorPoint = point;
    pulse.getAnimations().forEach((animation) => animation.cancel());
    if (point.gesture === "click" || point.gesture === "drop") {
      pulse.animate([{opacity: .95, transform: "scale(.4)"}, {opacity: 0, transform: "scale(1.35)"}],
        {duration: reduceCursorMotion.matches ? 100 : 350, easing: "ease-out"});
    }
  }
  aiCursorAnimating = false;
}

function renderAiCursor(mission, detail) {
  if (mission.state !== "running" || $("preview").hidden) {
    if (!$("ai-cursor").hidden) hideAiCursor();
    return;
  }
  const trail = detail.pointerTrail || [];
  const points = aiCursorId === null ? trail.slice(-1) : trail.filter((point) => point.id > aiCursorId);
  if (points.length) {
    aiCursorId = points.at(-1).id;
    aiCursorQueue.push(...points);
    void animateAiCursor();
  } else if (aiCursorPoint && !aiCursorAnimating) {
    $("ai-cursor").style.transform = cursorPosition(aiCursorPoint);
  }
}

function clearPreview() {
  imageId = -1;
  browser = null;
  pointer = null;
  aiCursorId = null;
  hideAiCursor();
  $("preview").removeAttribute("src");
  $("preview").hidden = true;
  $("preview-empty").hidden = false;
}

function session() {
  return sessions.find((row) => row.id === selected);
}

function select(id) {
  if (selected !== id) {
    clearPreview();
    $("reasoning-panel").open = false;
    document.querySelector(".instructions").open = false;
  }
  selected = id;
  if (document.body.classList.contains("narrow")) sidebarPreference = null;
  $("workspace").scrollTop = 0;
  showSessions();
}

function showSessions() {
  view = selected ? "sessions" : "overview";
  status("notice", "");
  refresh();
}

function showOverview() {
  select(null);
}

let overviewKey;
function renderOverview() {
  const search = $("session-search").value.trim().toLocaleLowerCase();
  const filter = $("state-filter").value;
  const rows = sessions.filter(mission => {
    if (!(mission.name + " " + mission.host).toLocaleLowerCase().includes(search)) return false;
    if (filter === "attention") return ["login", "blocked"].includes(mission.state);
    if (filter === "running") return ["running", "opening", "stopping"].includes(mission.state);
    return filter === "all" || filter === mission.state;
  });
  const key = JSON.stringify([sessions.length, rows]);
  if (overviewKey === key) return;
  overviewKey = key;
  const total = sessions.length;
  text("overview-count", rows.length === total ? total + (total === 1 ? " session" : " sessions")
    : rows.length + " of " + total + " sessions");
  $("no-results").hidden = !!rows.length;
  const list = $("session-list");
  const existing = new Map(Array.from(list.children, row => [row.dataset.session, row]));
  const focused = list.contains(document.activeElement) && document.activeElement.dataset.session;
  list.replaceChildren(...rows.map(mission => {
    const row = existing.get(mission.id) || node("button", "", "overview-row");
    row.type = "button";
    row.dataset.session = mission.id;
    const active = ["running", "login", "paused"].includes(mission.state);
    let screen = row.querySelector(".live-screen");
    if (!screen || row.dataset.state !== mission.state) {
      screen = node("span", "", "live-screen");
      const empty = node("span", "", "tile-placeholder");
      empty.append(icon("E774"), node("span", active || mission.state === "opening" ?
        "Connecting to Chrome…" : "Browser closed"));
      screen.append(empty);
      if (active) {
        const img = node("img");
        img.alt = "Live view of " + mission.name;
        img.draggable = false;
        img.hidden = true;
        img.addEventListener("load", () => { img.hidden = false; empty.hidden = true; });
        screen.append(img);
      }
    }
    row.dataset.state = mission.state;
    const name = node("span", "", "row-name");
    name.append(node("strong", mission.name), node("small", mission.host + " · " +
      (mission.mode === "goal" ? "Goal" : "Auto")));
    const metric = node("span", "", "row-progress");
    if (mission.mode === "goal" && mission.progressPercent != null) {
      const progress = node("progress");
      progress.value = mission.progressPercent;
      progress.max = 100;
      metric.append(progress, node("span", mission.progressPercent + "%"));
    } else if (mission.currentStep) {
      metric.textContent = "Step " + mission.currentStep;
    }
    const badge = node("span", mission.retry || states[mission.state], "status status-" +
      (mission.retry ? "paused" : mission.state));
    badge.prepend(node("i"));
    const header = node("span", "", "tile-heading");
    header.append(name, badge);
    const footer = node("span", "", "tile-footer");
    footer.append(metric, node("span", "Open session"), icon("E76C"));
    row.replaceChildren(header, screen, footer);
    return row;
  }));
  if (focused) Array.from(list.children).find(row => row.dataset.session === focused)?.focus({preventScroll: true});
}

function visiblePreviews() {
  if (view !== "overview" || document.hidden) return null;
  const versions = {};
  const panel = $("workspace").getBoundingClientRect();
  for (const screen of $("session-list").querySelectorAll(".live-screen")) {
    const img = screen.querySelector("img");
    if (!img) continue;
    const box = screen.getBoundingClientRect();
    if (box.bottom > panel.top && box.top < panel.bottom)
      versions[screen.parentElement.dataset.session] = Number(img.dataset.version || -1);
  }
  return versions;
}

function updatePreviews(previews) {
  for (const row of $("session-list").children) {
    const frame = previews?.[row.dataset.session];
    const img = row.querySelector("img");
    if (!frame || !img || Number(img.dataset.version) === frame.version) continue;
    img.dataset.version = frame.version;
    img.src = "data:image/jpeg;base64," + frame.jpeg;
  }
}

$("session-search").addEventListener("input", renderOverview);
$("state-filter").addEventListener("change", renderOverview);
$("reset-search").addEventListener("click", () => {
  $("session-search").value = "";
  $("state-filter").value = "all";
  renderOverview();
  $("session-search").focus();
});

function setKeyState(saved) {
  hadKey = saved;
  $("api-key").value = "";
  $("api-key").placeholder = saved ? "Key already set" : "";
  $("clear-key").hidden = !saved;
}

function resetDiscovery() {
  settingsRevision += 1;
  $("detect").disabled = false;
  $("models").replaceChildren();
  status("settings-status", "");
}

function selectProvider() {
  resetDiscovery();
  const provider = $("provider").value;
  const {Local, Cloud} = settings.providers;
  const address = Local[provider] || Cloud[provider];
  const saved = provider === settings.provider;
  $("api").readOnly = Boolean(address);
  $("api").value = address && saved ? settings.api : address || customAddress;
  const sameServer = saved && $("api").value === settings.api;
  $("model").value = sameServer ? settings.model : "";
  text("key-hint", (Cloud[provider] ? "Required for quizzes" : "Optional") + " · Kept in memory only");
  setKeyState(sameServer && settings.hasKey);
}

$("provider").addEventListener("change", selectProvider);
$("api").addEventListener("input", () => {
  customAddress = $("api").value;
  resetDiscovery();
  setKeyState(false);
  $("model").value = "";
});
$("api-key").addEventListener("input", resetDiscovery);

function showSettings() {
  view = "settings";
  if (!settingsDraft) {
    settingsDraft = true;
    $("provider").replaceChildren();
    for (const [label, providers] of Object.entries(settings.providers)) {
      const group = node("optgroup");
      group.label = label;
      for (const name of Object.keys(providers)) group.append(new Option(name, name));
      $("provider").append(group);
    }
    $("provider").append(new Option("Custom API", "Custom"));
    $("provider").value = settings.provider;
    customAddress = settings.provider === "Custom" ? settings.api : "";
    selectProvider();
    $("reasoning").value = settings.reasoning || "auto";
    $("parallel-requests").value = settings.parallelRequests || 1;
  }
  status("notice", "");
  renderViews(session());
}

function showActivity() {
  view = "activity";
  status("notice", "");
  renderViews(session());
  refresh();
}

function renderViews(mission) {
  updateSidebar();
  if (view !== "overview" && overviewKey !== undefined) {
    $("session-list").replaceChildren();
    overviewKey = undefined;
  }
  $("settings-view").hidden = view !== "settings";
  $("activity-view").hidden = view !== "activity";
  $("session-view").hidden = view !== "sessions" || !mission;
  $("overview-view").hidden = view !== "overview" || !sessions.length;
  $("empty-view").hidden = view !== "overview" || !!sessions.length;
  if (view === "overview") renderOverview();
  text("breadcrumb", view === "sessions" ? "‹ All sessions" : "All sessions");
  for (const [id, section] of [["settings-nav", "settings"], ["ai-nav", "activity"], ["overview-nav", "overview"]]) {
    if (view === section) $(id).setAttribute("aria-current", "page");
    else $(id).removeAttribute("aria-current");
  }
}

function renderSidebar(data) {
  const key = JSON.stringify([view, selected, data.sessions.map(({id, name, mode, state}) => [id, name, mode, state])]);
  if (key !== lastSidebar) {
    lastSidebar = key;
    const scroll = $("sessions").scrollTop;
    const focus = document.activeElement?.dataset.session;
    $("sessions").replaceChildren(...data.sessions.map((mission) => {
      const tab = node("button", "", "session-tab");
      tab.type = "button";
      tab.dataset.session = mission.id;
      if (view === "sessions" && mission.id === selected) tab.setAttribute("aria-current", "page");
      tab.title = mission.name;
      const symbol = node("span", "", "session-icon");
      symbol.append(icon(mission.mode === "goal" ? "E81E" : "E9D5"));
      const details = node("div");
      details.append(node("h3", mission.name), node("small", states[mission.state], "state-" + mission.state));
      tab.append(symbol, details);
      return tab;
    }));
    $("sessions").scrollTop = scroll;
    if (focus) Array.from($("sessions").children).find((tab) => tab.dataset.session === focus)?.focus({preventScroll: true});
  }
  text("session-count", data.sessions.length ? String(data.sessions.length) : "");
  const active = data.sessions.filter((mission) => activeStates.has(mission.state)).length;
  $("activity-count").hidden = !active;
  text("activity-count", active ? `${active} active session${active > 1 ? "s" : ""}` : "");
  const inFlight = data.ai.active.length;
  const waiting = data.ai.waiting.length;
  $("queue-shortcut").hidden = !(inFlight || waiting);
  text("queue-shortcut-text", `AI · ${inFlight} in flight · ${waiting} waiting`);
  const model = data.settings.model;
  text("sidebar-provider", data.settings.provider === "Custom" ? "Custom API" : data.settings.provider || "AI model");
  text("sidebar-model", model.split(/[\\/]/).at(-1) || "Set up a model");
  $("sidebar-model").title = model;
}

function actionButton(command, label, glyph, kind = "secondary") {
  const button = node("button", "", "button " + kind);
  button.type = "button";
  button.dataset.do = command;
  button.append(icon(glyph), document.createTextNode(label));
  return button;
}

function renderActions(mission) {
  const key = mission.id + ":" + mission.state + ":" + browserName;
  if (key === lastActions) return;
  lastActions = key;
  const state = mission.state;
  const actions = [];
  if (!activeStates.has(state)) {
    actions.push(actionButton("edit", "Edit", "E70F"));
    actions.push(actionButton("login", `Open ${browserName}`, "E8D7"));
    actions.push(actionButton("start", ["stopped", "blocked"].includes(state) ? "Resume" : "Start", "E768", "primary"));
  } else {
    if (state !== "stopping") actions.push(actionButton("stop", "Stop", "E71A"));
    if (state === "login") actions.push(actionButton("lock", "Continue", "E768", "primary"));
    if (state === "running") actions.push(actionButton("pause", `Control ${browserName}`, "E769", "primary"));
    if (state === "paused") actions.push(actionButton("resume", "Resume AI", "E768", "primary"));
  }
  $("actions").replaceChildren(...actions);
}

function ownerName(owner) {
  return owner ? sessions.find(({id}) => id === owner)?.name || "Session" : "Settings";
}

function renderLog(id, context, logs, empty, source) {
  const journal = $(id);
  const key = JSON.stringify(logs);
  if (key === journal.dataset.log && context === journal.dataset.context) return;
  const nearEnd = journal.scrollHeight - journal.scrollTop - journal.clientHeight < 30;
  const switched = context !== journal.dataset.context;
  journal.dataset.log = key;
  journal.dataset.context = context;
  const entries = logs.map((row) => {
    const line = node("div", "", "journal-entry");
    const body = node("div", "", "log-body");
    body.append(node("small", source(row), "log-source level-" + row.level), node("span", row.text));
    line.append(node("time", row.time), body);
    return line;
  });
  journal.replaceChildren(...(entries.length ? entries : [node("p", empty)]));
  if (nearEnd || switched) journal.scrollTop = journal.scrollHeight;
}

function renderTurns(mission, turns) {
  const journal = $("ai-turns");
  const key = JSON.stringify(turns);
  const switched = journal.dataset.context !== mission.id;
  if (!switched && journal.dataset.log === key) return;
  const nearEnd = journal.scrollHeight - journal.scrollTop - journal.clientHeight < 30;
  journal.dataset.context = mission.id;
  journal.dataset.log = key;
  const entries = turns.map((turn) => {
    const entry = node("article", "", "ai-turn");
    const mode = {none: "Fast", low: "Reasoning (low)", xhigh: "Reasoning (xhigh)"}[turn.effort];
    entry.append(node("h3", `Step ${turn.step} · ${mode} · ${turn.status}`));
    if (turn.reasoning) entry.append(node("h4", "Reasoning"), node("div", turn.reasoning, "turn-text"));
    if (turn.answer || (turn.response && !turn.plan)) {
      entry.append(node("h4", "Response"), node("div", turn.answer || turn.response, "turn-text"));
    }
    if (turn.plan) entry.append(node("h4", "Proposed actions"), node("div", turn.plan, "turn-text"));
    if (turn.summary) entry.append(node("h4", "Explanation"), node("div", turn.summary, "turn-summary"));
    return entry;
  });
  journal.replaceChildren(...(entries.length ? entries : [node("p", "AI responses will appear here when the session starts.")]));
  if (switched || nearEnd) journal.scrollTop = journal.scrollHeight;
}

function elapsed(seconds) {
  const whole = Math.max(0, Math.floor(seconds));
  if (whole < 60) return `${whole}s`;
  return `${Math.floor(whole / 60)}m ${String(whole % 60).padStart(2, "0")}s`;
}

function renderQueue(id, requests, now, waiting) {
  const items = requests.map((request, index) => {
    const entry = node("div", "", "queue-entry");
    const title = node("div");
    title.append(node("strong", request.label), node("small", ownerName(request.owner)));
    const age = elapsed(now - (waiting ? request.queuedAt : request.startedAt));
    entry.append(title, node("span", waiting ? `#${index + 1} · ${age}` : age, "queue-age"));
    return entry;
  });
  $(id).replaceChildren(...(items.length ? items : [
    node("p", waiting ? "No requests waiting." : "No requests in flight.", "queue-empty"),
  ]));
}

// OpenRouter Qwen4 35B A3B reference rates, USD per million tokens, Dec 2026.
const referenceRates = {input: 0.024, output: 0.144};
let latestUsage;
$("usage-period").addEventListener("change", () => renderUsage(latestUsage));

function renderUsage(usage) {
  latestUsage = usage;
  const period = $("usage-period").value;
  const {input = 0, output = 0, missing = 0, unsplit = 0, requests = 0} = usage?.[period] || {};
  const total = input + output + unsplit;
  const count = n => n.toLocaleString("en-US");
  const {input: inRate, output: outRate} = referenceRates;
  const cost = (input * inRate + output * outRate) / 1e6;
  const usd = n => n > 0 && n < 0.00001 ? "<$0.00001" :
    n.toLocaleString("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 5});
  text("usage-total", count(total));
  text("usage-input", count(input));
  text("usage-output", count(output));
  text("usage-cost", input + output ? usd(cost) : "—");
  $("input-share").style.width = `${100 * input / (total || 1)}%`;
  $("output-share").style.width = `${100 * output / (total || 1)}%`;
  const since = period === "total" && usage?.since ? ` · Since ${usage.since}` : "";
  text("usage-summary", requests ? `${count(requests - missing)} of ${count(requests)} responses reported tokens${since}` :
    "Waiting for the first model response.");
  const warnings = [];
  if (missing) warnings.push("Totals exclude responses without usage data.");
  if (unsplit) warnings.push(`${count(unsplit)} tokens have no input/output breakdown and are excluded from cost.`);
  if (usage?.saved === false) warnings.push("Could not save or load usage history.");
  $("usage-warning").hidden = !warnings.length;
  text("usage-warning", warnings.join(" "));
  text("usage-pricing", `Qwen4 35B A3B · OpenRouter equivalent for all models at $${inRate} input / $${outRate} output per million tokens. Local Q8 running costs vary.`);
}

function renderActivity(ai) {
  renderUsage(ai.usage);
  text("queue-limit", `${ai.limit} concurrent slot${ai.limit > 1 ? "s" : ""}`);
  text("inflight-count", String(ai.active.length));
  text("waiting-count", String(ai.waiting.length));
  renderQueue("queue-active", ai.active, ai.now, false);
  renderQueue("queue-waiting", ai.waiting, ai.now, true);
  renderLog("ai-journal", "activity", ai.logs || [], "Start a session or discover models to see AI activity.",
    (row) => ownerName(row.owner));
}

function renderChrome(mission, detail) {
  const manual = ["login", "paused"].includes(mission.state);
  const section = $("session-view");
  if (section.classList.contains("manual") !== manual) {
    section.classList.toggle("manual", manual);
    $("workspace").scrollTop = 0;
    if (manual) {
      $("browser-toolbar").append($("actions"));
    } else {
      section.querySelector(".page-head").append($("actions"));
    }
  }
  $("login-info").hidden = mission.state !== "login" || !detail.intervention;
  text("intervention-message", detail.intervention || "");
  const frame = manual ? detail.browser : null;
  if (frame?.token !== browser?.token) {
    pointer = null;
    status("browser-input-status", "", "error");
  }
  browser = frame;
  $("browser-toolbar").hidden = !manual;
  $("browser-keys").hidden = !frame;
  surface.classList.toggle("interactive", Boolean(frame));
  surface.tabIndex = frame ? 0 : -1;
  const selector = $("chrome-tab");
  const key = JSON.stringify(frame?.tabs || []);
  if (key !== selector.dataset.tabs) {
    selector.dataset.tabs = key;
    selector.replaceChildren(...(frame?.tabs || []).map((tab) => {
      const option = node("option", tab.label);
      option.value = tab.id;
      return option;
    }));
  }
  if (frame && selector.value !== frame.target) selector.value = frame.target;
  selector.disabled = !frame;
  for (const button of $("browser-toolbar").querySelectorAll("[data-browser]")) button.disabled = !frame;
  $("fill-credentials").hidden = !mission.hasCredentials;
}

function renderSession(mission, detail, ai) {
  text("session-title", mission.name);
  const goalMode = mission.mode === "goal";
  text("mode-label", goalMode ? "Goal mode" : "Auto mode");
  text("session-host", mission.host);
  renderActions(mission);
  text("session-goal", mission.goal || goals[mission.mode]);
  const [step, total] = detail.step || [0, mission.max_steps];
  const estimate = goalMode ? detail.progress : null;
  const progressLabel = goalMode ? (estimate?.percent === 100 ? "Goal completed" : "Estimated progress") : "Steps";
  text("step-label", progressLabel);
  text("step-count", goalMode ? (estimate ? `${estimate.percent}%` : "—") : `${step} / ${total}`);
  $("steps").hidden = goalMode && !estimate;
  $("steps").max = goalMode ? 100 : total;
  $("steps").value = goalMode ? estimate?.percent ?? 0 : step;
  $("steps").setAttribute("aria-label", progressLabel);
  $("progress-basis").hidden = !estimate?.basis;
  text("progress-basis", estimate?.basis || "");
  const badge = $("preview-status");
  badge.className = "status status-" + mission.state;
  const position = ai.waiting.findIndex((request) => request.owner === mission.id);
  const processing = ai.active.find((request) => request.owner === mission.id);
  const phase = detail.submitIn ? `Validating in ${detail.submitIn}s` : position !== -1 ? `Waiting for AI · #${position + 1}` :
    processing ? `Waiting for AI · ${elapsed(ai.now - processing.startedAt)}` : detail.phase;
  badge.lastElementChild.textContent = mission.state === "running" && phase ? phase : states[mission.state];
  const activePhase = !goalMode && mission.state === "running" && Boolean(step);
  $("preview-step").hidden = !activePhase;
  text("preview-step", activePhase ? `Step ${step}` : "");
  if (Object.hasOwn(detail, "image")) {
    const image = $("preview");
    if (detail.image) image.src = "data:image/jpeg;base64," + detail.image;
    else image.removeAttribute("src");
    image.hidden = !detail.image;
    $("preview-empty").hidden = Boolean(detail.image);
  }
  renderChrome(mission, detail);
  renderAiCursor(mission, detail);
  text("preview-hint", activeStates.has(mission.state) ? `Waiting for ${browserName}…` : `Start or open ${browserName}.`);
  const running = mission.state === "running";
  $("ai-indicator").classList.toggle("busy", running || mission.state === "opening");
  text("ai-step", step ? "Step " + step : "");
  const current = processing && position === -1
    ? (detail.phase || "Analyzing") + " · " + elapsed(ai.now - processing.startedAt) : phase;
  text("ai-phase", running && current ? current : states[mission.state]);
  const note = detail.lastNote || "";
  $("ai-note").hidden = !note;
  text("ai-note", "Last proposal · " + note);
  $("open-notes").hidden = !goalMode;
  text("open-notes", "Lesson notes" + (detail.lessons == null ? "" : " · " + detail.lessons));
  if ($("reasoning-panel").open) renderTurns(mission, detail.turns);
  renderLog("journal", mission.id, detail.logs, "Session events will appear here after you start.", (row) => row.area);
}

async function refresh() {
  if (!api) return;
  const request = ++requestId;
  const lookedUp = selected;
  try {
    const data = await api.state(view === "sessions" ? lookedUp : null, imageId, view === "activity",
      $("reasoning-panel").open, visiblePreviews());
    if (request !== requestId) return;
    sessions = data.sessions;
    text("build", data.build);
    settings = data.settings;
    goals = data.goals;
    browserName = data.browserName || "Browser";
    text("browser-name", browserName);
    if (view === "sessions" && !session()) return showOverview();
    const mission = session();
    renderSidebar(data);
    renderViews(mission);
    if (view === "overview") updatePreviews(data.previews);
    if (mission && view === "sessions" && lookedUp === selected) {
      imageId = data.detail.imageId;
      renderSession(mission, data.detail, data.ai);
    }
    if (view === "activity") renderActivity(data.ai);
  } catch {
    status("notice", "Could not reach the CQMaster engine.");
  }
}

function updateStepSetting(mode) {
  const goalMode = mode === "goal";
  $("goal-help").hidden = !goalMode;
  $("step-setting").hidden = goalMode;
  $("step-setting-help").hidden = goalMode;
  missionForm.elements.namedItem("max_steps").disabled = goalMode;
}

function showMission(mission) {
  editing = mission?.id || null;
  missionForm.reset();
  for (const [name, value] of Object.entries({
    name: mission?.name || "", url: mission?.url || "", mode: mission?.mode || "goal",
    goal: mission?.goal || goals.goal || "", max_steps: mission?.max_steps || 150,
    extra_sites: mission?.extra_sites || "", answer_delay: mission?.answer_delay ?? 0,
    login_origin: mission?.login_origin || "", reasoning: mission?.reasoning || "",
  })) missionForm.elements.namedItem(name).value = value;
  updateStepSetting(mission?.mode || "goal");
  $("advanced").open = false;
  $("session-credentials").open = false;
  $("clear-credentials").hidden = !mission?.hasCredentials;
  text("credential-status", mission?.hasCredentials ?
    "Credentials are saved on this PC. Enter both values to replace them. You can edit the sign-in address separately." :
    "Saved credentials can fill a sign-in form from the browser panel.");
  text("mission-heading", editing ? "Edit session" : "New session");
  text("mission-submit", editing ? "Save session" : "Create session");
  $("delete-mission").hidden = !editing;
  status("mission-status", "");
  dialog.showModal();
}

async function control(command, button) {
  button.disabled = true;
  try {
    const response = await api.control(selected, command);
    if (response.error) status("notice", response.error);
    await refresh();
  } catch {
    status("notice", "Could not send the command to CQMaster.");
  } finally {
    button.disabled = false;
  }
}

document.addEventListener("click", (event) => {
  const candidate = event.target.closest("button");
  if (!candidate) return;
  if (candidate.dataset.session) select(candidate.dataset.session);
  switch (candidate.dataset.do) {
    case "overview": showOverview(); break;
    case "settings": showSettings(); break;
    case "open-logs": window.pywebview.api.open_diagnostic_logs(); break;
    case "activity": showActivity(); break;
    case "cancel-settings":
      settingsDraft = false;
      setKeyState(false);
      resetDiscovery();
      showSessions();
      break;
    case "new": showMission(null); break;
    case "edit": showMission(session()); break;
    case "start": case "login": case "lock": case "pause": case "resume": case "stop":
      control(candidate.dataset.do, candidate); break;
  }
});

$("home").addEventListener("click", showOverview);
$("expand-chrome").addEventListener("click", () => {
  const expanded = $("session-view").classList.toggle("browser-expanded");
  const label = expanded ? "Restore browser panel" : "Expand browser panel";
  $("expand-chrome").setAttribute("aria-label", label);
  $("expand-chrome").setAttribute("aria-pressed", String(expanded));
  $("expand-chrome").title = label;
});

function sendBrowser(action) {
  if (!browser || !selected || view !== "sessions") return;
  const id = selected;
  const token = browser.token;
  browserQueue = browserQueue.then(async () => {
    if (selected !== id || browser?.token !== token || view !== "sessions") return;
    try {
      const result = await api.browser_input(id, token, action);
      if (selected === id && browser?.token === token)
        status("browser-input-status", result.error || "", "error");
    } catch {
      if (selected === id) status("browser-input-status", `Could not send input to ${browserName}.`, "error");
    }
  });
}

function browserPoint(event) {
  const image = $("preview");
  if (!browser || image.hidden || !image.complete || !image.naturalWidth) return null;
  const box = image.getBoundingClientRect();
  const scale = Math.min(box.width / image.naturalWidth, box.height / image.naturalHeight);
  const width = scale * image.naturalWidth, height = scale * image.naturalHeight;
  const x = (event.clientX - box.left - (box.width - width) / 2) / width;
  const y = (event.clientY - box.top - (box.height - height) / 2) / height;
  return {x, y};
}

const inside = (point) => point && point.x >= 0 && point.x < 1 && point.y >= 0 && point.y < 1;
const clamp = (value) => Math.max(0, Math.min(0.99999, value));
surface.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || !event.isPrimary) return;
  const point = browserPoint(event);
  if (!inside(point)) return;
  event.preventDefault();
  surface.focus({preventScroll: true});
  surface.setPointerCapture(event.pointerId);
  pointer = {point, x: event.clientX, y: event.clientY, id: event.pointerId};
});
surface.addEventListener("pointerup", (event) => {
  if (pointer?.id !== event.pointerId) return;
  const start = pointer;
  pointer = null;
  const end = browserPoint(event);
  if (!end) return;
  if (Math.hypot(event.clientX - start.x, event.clientY - start.y) >= 6) {
    sendBrowser({type: "drag", ...start.point, endX: clamp(end.x), endY: clamp(end.y)});
  } else {
    sendBrowser({type: "click", ...start.point});
  }
});
surface.addEventListener("pointercancel", () => { pointer = null; });
surface.addEventListener("wheel", (event) => {
  const point = browserPoint(event);
  if (!inside(point)) return;
  event.preventDefault();
  if (!wheel) setTimeout(() => {
    if (wheel && wheel.token === browser?.token) {
      const {x, y, deltaX, deltaY} = wheel;
      sendBrowser({type: "wheel", x, y, deltaX, deltaY});
    }
    wheel = null;
  }, 50);
  if (wheel?.token !== browser.token) wheel = {token: browser.token, ...point, deltaX: 0, deltaY: 0};
  const multiplier = event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? 600 : 1;
  for (const axis of ["deltaX", "deltaY"])
    wheel[axis] = Math.max(-2000, Math.min(2000, wheel[axis] + event[axis] * multiplier));
}, {passive: false});
surface.addEventListener("keydown", (event) => {
  if (!browser || event.isComposing || ["Shift", "Control", "Alt", "Meta"].includes(event.key)) return;
  if (event.key === "Escape" && event.shiftKey) {
    event.preventDefault();
    $("chrome-tab").focus();
    return;
  }
  if (event.ctrlKey && event.key.toLowerCase() === "v") return;
  event.preventDefault();
  const modifiers = (event.altKey ? 1 : 0) | (event.ctrlKey ? 2 : 0) | (event.metaKey ? 4 : 0) | (event.shiftKey ? 8 : 0);
  sendBrowser({type: "key", key: event.key, code: event.code, modifiers});
});
surface.addEventListener("paste", (event) => {
  if (!browser) return;
  event.preventDefault();
  const value = event.clipboardData?.getData("text/plain");
  if (value) sendBrowser({type: "paste", text: value.slice(0, 8192)});
});
for (const button of $("browser-toolbar").querySelectorAll("[data-browser]"))
  button.addEventListener("click", () => sendBrowser({type: button.dataset.browser}));
$("chrome-tab").addEventListener("change", (event) => sendBrowser({type: "tab", target: event.target.value}));

for (const id of ["dismiss", "cancel"]) $(id).addEventListener("click", () => dialog.close());
$("delete-mission").addEventListener("click", () => {
  const mission = sessions.find((row) => row.id === editing);
  if (!mission) return;
  text("delete-name", mission.name);
  status("delete-status", "");
  deleteDialog.showModal();
});
$("delete-cancel").addEventListener("click", () => deleteDialog.close());
deleteDialog.addEventListener("cancel", (event) => {
  if ($("delete-confirm").disabled) event.preventDefault();
});
$("delete-confirm").addEventListener("click", async () => {
  const id = editing;
  const confirm = $("delete-confirm");
  const cancel = $("delete-cancel");
  confirm.disabled = cancel.disabled = true;
  status("delete-status", "");
  try {
    const result = await api.delete_mission(id);
    if (result.error) {
      status("delete-status", result.error, "error");
      return;
    }
    sessions = sessions.filter((row) => row.id !== id);
    deleteDialog.close();
    dialog.close();
    editing = null;
    showOverview();
    if (result.warning) status("notice", result.warning);
  } catch {
    status("delete-status", "Could not delete the session.", "error");
  } finally {
    confirm.disabled = cancel.disabled = false;
  }
});
missionForm.addEventListener("change", (event) => {
  if (event.target.name !== "mode") return;
  updateStepSetting(event.target.value);
  const field = missionForm.elements.namedItem("goal");
  if (!field.value.trim() || Object.values(goals).includes(field.value.trim())) field.value = goals[event.target.value];
});
missionForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("mission-submit");
  button.disabled = true;
  try {
    const result = await api.save_mission({...Object.fromEntries(new FormData(missionForm)), id: editing});
    if (result.error) status("mission-status", result.error, "error");
    else {
      dialog.close();
      select(result.id);
    }
  } catch {
    status("mission-status", "Could not save the session.", "error");
  } finally {
    button.disabled = false;
  }
});

function settingsValues() {
  return {...Object.fromEntries(new FormData(settingsForm)), keepKey: hadKey && !$("api-key").value};
}

$("clear-key").addEventListener("click", () => {
  resetDiscovery();
  setKeyState(false);
  $("api-key").focus();
});

$("detect").addEventListener("click", async () => {
  const revision = settingsRevision;
  $("detect").disabled = true;
  status("settings-status", "Discovering models… See AI activity for queue status.");
  try {
    const result = await api.detect_models(settingsValues());
    if (revision !== settingsRevision) return;
    if (result.error) status("settings-status", result.error, "error");
    else {
      $("models").replaceChildren(...result.models.map((name) => {
        const option = node("option");
        option.value = name;
        return option;
      }));
      if (!$("model").value && result.models.length === 1) $("model").value = result.models[0];
      status("settings-status", result.models.length === 1 ? "AI server reached. Found 1 model." :
        `Found ${result.models.length} models. Choose a model that supports images.`, "success");
    }
  } catch {
    if (revision === settingsRevision) status("settings-status", "Could not reach the CQMaster engine.", "error");
  } finally {
    if (revision === settingsRevision) $("detect").disabled = false;
  }
});

settingsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = settingsForm.querySelector("[type=submit]");
  resetDiscovery();
  const revision = settingsRevision;
  button.disabled = true;
  try {
    const result = await api.save_settings(settingsValues());
    if (revision !== settingsRevision) return;
    if (result.error) status("settings-status", result.error, "error");
    else {
      setKeyState(result.hasKey);
      status("settings-status", "Settings saved.", "success");
      await refresh();
    }
  } catch {
    if (revision === settingsRevision) status("settings-status", "Could not save settings.", "error");
  } finally {
    button.disabled = false;
  }
});

function connect() {
  if (api || !window.pywebview?.api) return;
  api = window.pywebview.api;
  async function poll() {
    await refresh();
    const live = view === "overview" && !document.hidden && sessions.some(m => activeStates.has(m.state));
    setTimeout(poll, live ? 300 : view === "sessions" && activeStates.has(session()?.state) ? 250 : 700);
  }
  poll();
}
window.addEventListener("pywebviewready", connect);
connect();
