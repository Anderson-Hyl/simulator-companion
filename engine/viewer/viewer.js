"use strict";
const byId = id => document.getElementById(id);
const initial = new URLSearchParams(location.hash.slice(1));
let run = initial.get("run") || "", current = initial.get("case") || "", step = initial.get("step") || "";
// A step picked by the person stays selected; otherwise each render picks the step that matters.
let stepChosen = initial.has("step");
let follow = false, listing = {runs: [], catalog: {}, suite: {cases: {}}, latest: {}, history: {}}, data = null;
let lastRender = "", lastStage = "", filter = "", firstLoad = true, revealCase = true;
let launching = false, savingReview = false, message = "";
let pendingRun = sessionStorage.getItem("pendingRun") || "";
const states = {PASS: "Passed", FAIL: "Failed", BLOCKED: "Blocked", UNVERIFIED: "Needs review", NOT_RUN: "Not run"};
const stepStates = {...states, RUNNING: "Running", COMPLETED: "Completed", PENDING: "Pending"};
const reviews = {reviewed: "Reviewed", passed: "Matches expectation", failed: "Does not match"};

function el(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined && text !== null) item.textContent = text;
  if (className) item.className = className;
  return item;
}
function runStarted(name) {
  const match = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})/.exec(name || "");
  return match ? new Date(+match[1], match[2] - 1, +match[3], +match[4], +match[5], +match[6]) : null;
}
function runLabel(name) {
  const started = runStarted(name);
  if (!started) return name;
  const time = started.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  return started.toDateString() === new Date().toDateString() ? time :
    started.toLocaleDateString([], {month: "short", day: "numeric"}) + " " + time;
}
function sideName(side) { return side.charAt(0).toUpperCase() + side.slice(1); }
function evidence(file) { return "/evidence/" + encodeURIComponent(run) + "/" + encodeURIComponent(file); }
function link(label, file) {
  const item = el("a", label);
  item.href = evidence(file); item.target = "_blank"; item.rel = "noopener";
  return item;
}
function json(path, body) {
  return request(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
}

function casesInRun() {
  const plans = (data?.events || []).filter(e => e.kind === "plan");
  const definitions = listing.suite.cases;
  const ids = new Set([...Object.keys(definitions), ...Object.keys(listing.catalog), ...plans.map(p => p.case)]);
  return [...ids].map(id => ({
    case: id, ...definitions[id],
    title: listing.catalog[id] || definitions[id]?.title || definitions[id]?.action || plans.find(p => p.case === id)?.title || id
  }));
}
function stepsInCase(rows) {
  const recorded = rows.filter(e => e.kind === "step");
  if (data?.legacy && rows.length) return [{step: "", action: "Archived run", expected: "This run contains verdicts and any captured screenshots."}];
  const plan = listing.suite.cases[current]?.steps || [];
  const byStep = new Map(recorded.map(e => [e.step, e]));
  return [...plan.map(s => ({...s, step: s.id, ...byStep.get(s.id)})), ...recorded.filter(e => !plan.some(s => s.id === e.step))];
}
function stepState(item, rows, verdict, finished) {
  const recorded = rows.filter(e => e.kind === "step");
  if (recorded.some(e => e.step === item.step)) {
    if (item.step === verdict?.step) return verdict.status;
    if (item.step === recorded.at(-1).step && !verdict && !finished) return "RUNNING";
    return "COMPLETED";
  }
  if (verdict || finished) return "NOT_RUN";
  return recorded.length ? "PENDING" : "";
}
// The step to show when nobody picked one: the one that decided the verdict, else the latest one.
function defaultStep(steps, rows, verdict) {
  const recorded = rows.filter(e => e.kind === "step");
  if (verdict?.step && steps.some(s => s.step === verdict.step)) return verdict.step;
  if (recorded.length) return recorded.at(-1).step;
  return steps[0]?.step ?? "";
}

function pin() { follow = false; }
function selectCase(id) {
  pin();
  const inRun = data?.events.some(e => e.kind === "plan" && e.case === id);
  const destination = inRun ? run : listing.latest?.[id]?.run || "";
  current = id; step = ""; stepChosen = false; message = "";
  if (destination === run) { render(true); return; }
  ++generation;
  run = destination; data = null; render(true); refresh();
}
function selectRun(name) {
  pin();
  if (name === run) return;
  ++generation;
  run = name; data = null; step = ""; stepChosen = false; message = ""; render(true); refresh();
}
function selectStep(id) { pin(); step = id; stepChosen = true; render(true); }
function move(delta) {
  const steps = stepsInCase((data?.events || []).filter(e => e.case === current));
  const target = steps[steps.findIndex(s => s.step === step) + delta];
  if (target) selectStep(target.step);
}

function render(force = false) {
  const events = data?.events || [], plans = casesInRun();
  const active = events.filter(e => e.kind === "case").at(-1)?.case || events.find(e => e.kind === "plan")?.case;
  if (follow && active) current = active;
  if (!plans.some(p => p.case === current)) current = Object.keys(listing.catalog)[0] || plans[0]?.case || "";
  const rows = events.filter(e => e.case === current), steps = stepsInCase(rows);
  const verdict = rows.find(e => e.kind === "result");
  const finished = events.some(e => e.kind === "end") && rows.some(e => e.kind === "plan");
  if (follow || !stepChosen || !steps.some(s => s.step === step)) {
    if (!follow) stepChosen = false;
    step = defaultStep(steps, rows, verdict);
  }
  const key = JSON.stringify([listing, data, follow, current, step, run, filter, launching, pendingRun, savingReview, message]);
  if (!force && key === lastRender) return;
  lastRender = key;
  const fragment = new URLSearchParams();
  if (run) fragment.set("run", run);
  if (current) fragment.set("case", current);
  if (step && stepChosen) fragment.set("step", step);
  history.replaceState(null, "", "#" + fragment.toString());
  const busy = !!listing.busy || launching || !!pendingRun;
  const plan = plans.find(p => p.case === current);
  const view = {events, plans, active, rows, steps, verdict, finished, busy, plan,
    runnable: Object.hasOwn(listing.catalog, current), inRun: rows.some(e => e.kind === "plan")};
  renderMasthead(view);
  renderLibrary(view);
  renderHead(view);
  renderTrack(view);
  renderStep(view);
  renderContext(view);
}

function renderMasthead({busy, plans}) {
  byId("suite").textContent = listing.suite.title;
  byId("ticket").textContent = listing.suite.title.includes(listing.suite.ticket || "\u0000") ? "" : listing.suite.ticket || "";
  document.title = listing.suite.title + " · Simulator companion";
  const last = listing.lastAttempt;
  let status = "Simulators are free";
  if (listing.chatHoldsSimulators) status = "The side chat is using the simulators";
  else if (launching) status = "Starting a run";
  else if (last && !last.terminal) {
    const finishedCases = Object.keys(last.results || {}).length;
    status = "Run in progress" + (finishedCases ? ", " + finishedCases + " case" + (finishedCases > 1 ? "s" : "") + " finished" : "");
  } else if (busy) status = "Another run is using the simulators";
  byId("session").textContent = status;
  byId("session").dataset.busy = String(busy);
  const available = Object.keys(listing.catalog).length;
  byId("start-all").disabled = busy || !available;
  byId("start-all").textContent = "Run all " + available + " automated";
  byId("live").hidden = follow || !last || last.terminal;
  const reviewed = plans.filter(p => listing.latest?.[p.case] ? listing.latest[p.case].review : listing.manualDone?.[p.case]).length;
  byId("summary").textContent = plans.length + " cases, " + available + " automated, " + reviewed + " reviewed";
}

function caseStatus(plan, events, active) {
  const id = plan.case, latest = listing.latest?.[id];
  // The list shows each case's latest attempt, so the viewed run counts only when it is that attempt.
  const scheduled = events.some(e => e.kind === "plan" && e.case === id) && (!latest || latest.run === run);
  const verdict = scheduled ? events.find(e => e.case === id && e.kind === "result") : null;
  const outcome = scheduled ? data?.reviewed?.[id] : latest?.review || listing.manualDone?.[id];
  if (outcome) return ["DONE", "Reviewed"];
  const status = verdict?.status || (!scheduled && latest?.status);
  if (status) return [status, states[status] || status];
  if (scheduled) return ["RUNNING", id === active ? (events.some(e => e.kind === "case") ? "Running" : "Preparing") : "Queued"];
  if (latest && listing.lastAttempt?.name === latest.run && !listing.lastAttempt.terminal) return ["RUNNING", "In progress"];
  if (plan.basis === "needs-decision") return ["DECISION", "Needs a decision"];
  return [Object.hasOwn(listing.catalog, id) ? "READY" : "MANUAL", ""];
}

function renderLibrary({plans, events, active}) {
  const nav = byId("cases"), focused = document.activeElement?.dataset?.case, query = filter.trim().toLowerCase();
  const nodes = [];
  let group;
  for (const plan of plans) {
    if (query && ![plan.case, plan.title, plan.group, plan.action].join(" ").toLowerCase().includes(query)) continue;
    if ((plan.group || "Cases") !== group) { group = plan.group || "Cases"; nodes.push(el("h3", group)); }
    const [state, label] = caseStatus(plan, events, active);
    const button = el("button", null, "case-row");
    button.type = "button"; button.dataset.case = plan.case; button.dataset.state = state;
    button.setAttribute("aria-current", String(current === plan.case));
    button.title = plan.title + (label ? ", " + label.toLowerCase() : state === "MANUAL" ? ", manual" : ", automated");
    button.append(el("b", plan.case), el("span", plan.title, "case-name"));
    if (label) button.append(el("small", label, "case-state"));
    button.onclick = () => selectCase(plan.case);
    nodes.push(button);
  }
  if (!nodes.length) nodes.push(el("p", "No case matches “" + filter.trim() + "”.", "empty"));
  nav.replaceChildren(...nodes);
  if (focused) nav.querySelector(`[data-case="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
  if (revealCase && plans.length) {
    nav.querySelector('[aria-current="true"]')?.scrollIntoView({block: "center"});
    revealCase = false;
  }
}

function verdictLine({events, rows, steps, verdict, finished, plan, runnable, inRun, active}) {
  const index = steps.findIndex(s => s.step === verdict?.step);
  const at = index >= 0 ? " at step " + (index + 1) + " of " + steps.length : "";
  const recorded = rows.filter(e => e.kind === "step");
  if (verdict?.status === "PASS") return ["PASS", "Passed all " + steps.length + " steps."];
  if (verdict?.status === "UNVERIFIED") return ["UNVERIFIED", "Needs your review" + at + ". " + (verdict.detail || "")];
  if (verdict?.status === "NOT_RUN") return ["NOT_RUN", "Not run. " + (verdict.detail || "")];
  if (verdict) return [verdict.status, (states[verdict.status] || verdict.status) + at + ". " + (verdict.detail || "")];
  if (inRun && current === active && !finished) {
    if (!recorded.length) return ["RUNNING", events.filter(e => !e.case && e.kind === "observed").at(-1)?.detail || "Preparing the simulators."];
    return ["RUNNING", "Running step " + (steps.findIndex(s => s.step === recorded.at(-1).step) + 1) + " of " + steps.length + "."];
  }
  if (inRun) return ["RUNNING", "Queued in this run."];
  if (plan?.basis === "needs-decision") return ["DECISION", "Waiting for a product decision before it can be tested."];
  if (runnable) return ["", "Not run yet. " + steps.length + " steps, " + steps.filter(s => s.setup).length + " of them setup."];
  return ["", "Manual case. Follow the steps on the simulators, then mark it done."];
}

function renderHead(view) {
  const {plan, rows, verdict, busy, runnable, inRun} = view;
  byId("case-id").textContent = current;
  byId("group").textContent = plan?.group || "";
  byId("title").textContent = plan?.title || "No cases available";
  let [tone, line] = verdictLine(view);
  const started = rows.find(e => e.kind === "case")?.time;
  if (verdict?.time && started) {
    const seconds = Math.max(0, Math.round((Date.parse(verdict.time) - Date.parse(started)) / 1000));
    line += " Took " + Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0") + ".";
  }
  byId("verdict-line").textContent = line;
  byId("verdict-line").dataset.tone = tone;
  const rerun = byId("rerun");
  rerun.hidden = !runnable; rerun.disabled = busy;
  rerun.textContent = (listing.history?.[current] || []).length ? "Run again" : "Run this case";
  renderReview(view);
  byId("notice").textContent = message || listing.catalogError || (data?.state === "Could not start" || data?.state?.includes("Interrupted") ?
    "The runner stopped early. Open the runner output below for details." : "");
  // Newest first: the first chip is the case's current result, the rest are earlier attempts.
  const attempts = (listing.history?.[current] || []).map((attempt, index) => {
    const chip = el("button", null, "attempt");
    chip.type = "button"; chip.dataset.state = attempt.review ? "DONE" : attempt.status || "RUNNING";
    chip.dataset.latest = String(index === 0);
    chip.setAttribute("aria-pressed", String(attempt.run === run));
    chip.append(el("span", runLabel(attempt.run), "attempt-time"), el("span", attemptOutcome(attempt)));
    if (index === 0) chip.append(el("span", "Latest", "attempt-tag"));
    chip.title = attempt.run;
    chip.onclick = () => selectRun(attempt.run);
    return chip;
  });
  if (attempts.length > 1) attempts.splice(1, 0, el("span", "Earlier", "attempts-label"));
  const guide = el("button", "Case guide", "attempt guide");
  guide.type = "button"; guide.setAttribute("aria-pressed", String(!run || !inRun));
  guide.onclick = () => selectRun("");
  byId("attempts").replaceChildren(...attempts, guide);
  renderEarlier(view);
}

function attemptOutcome(attempt) { return attempt.review ? reviews[attempt.review] : states[attempt.status] || "In progress"; }

// An earlier attempt keeps its evidence readable but says so above the case, so it is not taken for the current result.
function renderEarlier({inRun}) {
  const latest = listing.latest?.[current], banner = byId("earlier");
  const earlier = inRun && !!run && !!latest && latest.run !== run;
  byId("sheet").dataset.attempt = earlier ? "earlier" : "";
  banner.hidden = !earlier;
  if (!earlier) { banner.replaceChildren(); return; }
  const newer = (listing.history?.[current] || []).findIndex(attempt => attempt.run === run);
  const count = newer > 0 ? newer + " newer attempt" + (newer > 1 ? "s" : "") : "8 or more newer attempts";
  const back = el("button", "Show latest");
  back.type = "button"; back.onclick = () => selectRun(latest.run);
  banner.replaceChildren(el("strong", "Earlier attempt, " + runLabel(run)),
    el("span", count + " since. Latest at " + runLabel(latest.run) + ": " + attemptOutcome(latest) + "."), back);
}

function renderReview({verdict, inRun, runnable, plan}) {
  const box = byId("review-actions");
  const manual = !runnable && !inRun;
  const review = inRun ? data?.reviewed?.[current] : manual ? listing.manualDone?.[current] : null;
  const choices = [];
  if (review) {
    choices.push(el("span", "Reviewed: " + reviews[review], "reviewed"));
    choices.push(["Reopen review", null]);
  } else if (manual && plan?.basis !== "needs-decision" && current) {
    choices.push(["Mark as done", "reviewed"]);
  } else if (verdict?.status === "UNVERIFIED") {
    choices.push(["Matches expectation", "passed"], ["Does not match", "failed"]);
  } else if (verdict && verdict.status !== "NOT_RUN") {
    choices.push(["Mark as reviewed", "reviewed"]);
  }
  box.replaceChildren(...choices.map(choice => {
    if (choice instanceof Node) return choice;
    const [label, outcome] = choice, button = el("button", label);
    button.type = "button"; button.disabled = savingReview;
    if (outcome === "failed") button.dataset.tone = "FAIL";
    button.onclick = () => saveReview(inRun ? run : "", outcome);
    return button;
  }));
}

function renderTrack({steps, rows, verdict, finished}) {
  const list = byId("track"), focused = list.contains(document.activeElement) ? document.activeElement.dataset.step : undefined;
  list.hidden = data?.legacy || steps.length < 2;
  list.replaceChildren(...steps.map((item, index) => {
    const state = stepState(item, rows, verdict, finished);
    const row = el("li"), button = el("button", String(index + 1));
    button.type = "button"; button.dataset.step = item.step; button.dataset.state = state;
    button.dataset.setup = String(!!item.setup);
    button.setAttribute("aria-current", String(item.step === step));
    button.setAttribute("aria-label", "Step " + (index + 1) + (item.setup ? ", setup" : "") + ": " + item.action + (state ? ", " + stepStates[state] : ""));
    button.title = item.action;
    button.onclick = () => selectStep(item.step);
    row.append(button);
    return row;
  }));
  if (focused !== undefined) list.querySelector(`[data-step="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
}

function renderStep({steps, rows, verdict, finished, plan}) {
  const index = steps.findIndex(s => s.step === step), item = steps[index];
  const state = item ? stepState(item, rows, verdict, finished) : "";
  byId("step").hidden = !current;
  byId("step-position").textContent = data?.legacy ? "Archived evidence" : item ?
    "Step " + (index + 1) + " of " + steps.length + (item.setup ? ", setup" : "") + (state ? ". " + stepStates[state] + "." : "") : "";
  byId("step-position").dataset.state = state;
  byId("action").textContent = item?.action || plan?.action || plan?.title || "";
  byId("expected").textContent = item?.expected || plan?.expected || "See the case guide.";
  const result = verdict && (verdict.step === step || !steps.some(s => s.step === verdict.step));
  byId("result").hidden = !result;
  byId("result").dataset.state = verdict?.status || "";
  byId("result-state").textContent = result ? "Runner result: " + (states[verdict.status] || verdict.status) : "";
  byId("result-detail").textContent = result ? verdict.detail || "" : "";
  const observed = rows.filter(e => e.kind === "observed" && e.step === step);
  byId("observations").replaceChildren(...observed.map(e => el("li", e.detail)));
  renderStage(steps, rows);
}

function renderStage(steps, rows) {
  const images = rows.filter(e => e.kind === "image");
  const sides = Object.keys(listing.suite.targets || {}).length ? Object.keys(listing.suite.targets) : [...new Set(images.map(e => e.side))];
  const here = images.filter(e => e.step === step);
  const elsewhere = [...new Set(images.filter(e => e.step !== step).map(e => e.step))];
  const key = JSON.stringify([run, step, sides, here.map(e => e.file), elsewhere]);
  if (key === lastStage) return;
  lastStage = key;
  const stage = byId("stage");
  // A manual case never records screenshots, so an empty stage would only take space.
  stage.hidden = !sides.length || (!images.length && !Object.hasOwn(listing.catalog, current));
  const devices = sides.map(side => {
    const shot = here.find(e => e.side === side);
    const figure = el("figure", null, "device " + (side === "watch" ? "watch" : "phone"));
    if (shot) {
      const anchor = link("", shot.file), image = el("img");
      image.src = anchor.href; image.alt = sideName(side) + " screen at this step";
      image.onerror = () => figure.replaceChildren(el("p", sideName(side) + " screenshot could not be loaded.", "no-shot"));
      anchor.append(image);
      figure.append(anchor);
    } else {
      figure.classList.add("empty");
      figure.append(el("p", "No " + side + " screenshot at this step.", "no-shot"));
    }
    figure.append(el("figcaption", sideName(side)));
    return figure;
  });
  const others = elsewhere.map(id => {
    const position = steps.findIndex(s => s.step === id);
    const button = el("button", "Step " + (position + 1));
    button.type = "button"; button.onclick = () => selectStep(id);
    return button;
  });
  const hint = el("p", null, "stage-hint");
  if (others.length) hint.append(here.length ? "Other screenshots in this case: " : "Screenshots were taken at ",
    ...others.flatMap((b, i) => i ? [", ", b] : [b]), ".");
  else if (!images.length) hint.textContent = run ? "This case has no screenshots in this run." : "Screenshots appear here once the case has run.";
  stage.replaceChildren(el("div", null, "devices"), hint);
  stage.firstChild.append(...devices);
}

function renderContext({plan, runnable, steps, rows, verdict, finished}) {
  const decision = listing.suite.decisions?.[plan?.decision];
  const facts = [plan?.precondition || listing.suite.precondition,
    decision?.question && (decision.answer ? "Decision: " + decision.question + " " + decision.answer : "Open question: " + decision.question),
    plan?.source && "Source: " + plan.source,
    !runnable && !decision && "No automated steps for this case."].filter(Boolean);
  byId("prereq").replaceChildren(...facts.map(fact => el("span", fact)));
  const links = [];
  if (data?.logs?.includes(current + "-logs.txt")) links.push(link("Case log", current + "-logs.txt"));
  if (data?.report) links.push(link("Run report", "report.md"));
  if (data?.launcher) links.push(link("Runner output", "runner.log"));
  byId("links").replaceChildren(...links);
  const list = byId("step-list"), focused = list.contains(document.activeElement) ? document.activeElement.dataset.step : undefined;
  list.parentElement.hidden = data?.legacy || !steps.some(item => item.action);
  list.replaceChildren(...(data?.legacy ? [] : steps).map((item, index) => {
    const state = stepState(item, rows, verdict, finished);
    const row = el("li"), button = el("button", null, "step-row");
    button.type = "button"; button.dataset.step = item.step; button.dataset.state = state;
    button.setAttribute("aria-current", String(item.step === step));
    const text = el("span", null, "step-row-text");
    text.append(el("strong", item.action), el("span", item.expected, "step-row-expected"));
    button.append(el("span", String(index + 1), "step-number"), text,
      el("small", [item.setup ? "Setup" : "", stepStates[state] || ""].filter(Boolean).join(", "), "step-row-state"));
    button.onclick = () => selectStep(item.step);
    row.append(button);
    return row;
  }));
  if (focused !== undefined) list.querySelector(`[data-step="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
}

async function request(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw Error(body.error || "The companion server answered " + response.status + ".");
  }
  return response.json();
}
let generation = 0;
async function refresh() {
  const id = ++generation;
  try {
    const list = await request("/api/runs");
    if (id !== generation) return;
    if (firstLoad) {
      follow = !!list.busy && !initial.has("run") && !initial.has("case");
      // A link to a case without a run opens its latest run, as choosing it in the list does.
      if (!initial.has("run") && current && list.latest?.[current]) run = list.latest[current].run;
      firstLoad = false;
    }
    const name = follow ? list.runs[0] || "" : (list.runs.includes(run) ? run : "");
    const snapshot = name ? await request("/api/runs/" + encodeURIComponent(name)) : null;
    if (id !== generation) return;
    if (name && !current) current = snapshot?.events.find(e => e.kind === "plan")?.case || "";
    if (pendingRun && list.runs.includes(pendingRun) && list.lastAttempt &&
        (list.lastAttempt.name !== pendingRun || list.lastAttempt.terminal)) {
      pendingRun = ""; sessionStorage.removeItem("pendingRun");
    }
    listing = list; run = name; data = snapshot; render();
  } catch (error) { if (id === generation) byId("notice").textContent = error.message; }
}

async function start(selection) {
  if (launching || pendingRun || listing.busy) return;
  launching = true; message = ""; render(true);
  try {
    const result = await json("/api/start", {...selection, afterRun: listing.runs[0] || ""});
    pendingRun = result.run; sessionStorage.setItem("pendingRun", pendingRun);
    run = result.run; follow = true; step = ""; stepChosen = false; await refresh();
  } catch (error) { message = error.message; await refresh(); }
  finally { launching = false; render(true); }
}
async function saveReview(scope, outcome) {
  if (savingReview) return;
  pin();
  savingReview = true; message = ""; render(true);
  try { await json("/api/review", {run: scope, case: current, outcome}); await refresh(); }
  catch (error) { message = error.message; }
  finally { savingReview = false; render(true); }
}
byId("live").onclick = () => { follow = true; message = ""; step = ""; stepChosen = false; refresh(); };
byId("rerun").onclick = () => start({case: current});
byId("start-all").onclick = () => start({scope: "all"});
byId("search").oninput = event => { filter = event.target.value; render(true); };
document.addEventListener("keydown", event => {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.target.closest("input, textarea, select, [contenteditable]")) return;
  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    event.preventDefault();
    move(event.key === "ArrowLeft" ? -1 : 1);
  }
});

let chat = {configured: false, messages: [], outbox: []}, chatLoaded = false;
let chatError = "", chatSending = false, chatRendered = "", outboxTouched = false, settingOutbox = false;
const chatStates = {running: "Answering", failed: "Failed", stopped: "Stopped"};
const outboxStates = {pending: "Arrives with your next message to the main session", delivered: "Delivered to the main session",
  approved: "Approved", rejected: "Rejected", done: "Done"};
async function refreshChat() {
  try { chat = await request("/api/chat"); chatError = ""; chatLoaded = true; }
  catch (error) { chatError = error.message; }
  renderChat();
}
function chatTime(value) { return value ? new Date(value).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : ""; }
function chatMessage(message) {
  const item = el("li", null, "chat-message"), head = el("p", null, "chat-meta");
  item.dataset.role = message.role; item.dataset.state = message.state || "";
  head.append(el("b", message.role === "user" ? "You" : message.role === "summary" ? "Summary of earlier messages" : chat.agent || "Agent"),
    el("span", chatTime(message.time)));
  if (chatStates[message.state]) head.append(el("small", chatStates[message.state]));
  // Answers and summaries are Markdown; the person's own messages and failure output stay as typed,
  // apart from step references, which open that step.
  const body = el("div", null, "chat-text"), evidence = message.evidence || {};
  if (!message.text) body.textContent = message.state === "running" ? "Reading the evidence…" : "";
  else if (message.role === "user") body.append(...textWithReferences(message.text, {reference: referenceChip}));
  else if (message.state === "failed") body.textContent = message.text;
  else { body.classList.add("md"); body.append(...markdown(message.text, {evidence, reference: referenceChip})); }
  item.append(head, body);
  const shots = [...new Set(Object.values(evidence))].filter(address => address.endsWith(".png")).slice(0, 6);
  if (shots.length) {
    const strip = el("div", null, "chat-shots");
    strip.append(...shots.map(address => {
      const anchor = el("a"), image = el("img");
      anchor.href = address; anchor.target = "_blank"; anchor.rel = "noopener"; anchor.title = decodeURIComponent(address.split("/").pop());
      image.src = address; image.alt = anchor.title; image.loading = "lazy";
      anchor.append(image);
      return anchor;
    }));
    item.append(strip);
  }
  const changed = Object.entries(message.repositoryChanges || {});
  if (changed.length) item.append(el("p", "This answer changed the repository, so the main session will decide whether to keep or revert it: " +
    changed.map(([repository, files]) => repository + (files.length ? " (" + files.join(", ") + ")" : " (HEAD moved)")).join("; "), "chat-warning"));
  if (message.state === "running" && message.activity) item.append(el("p", message.activity, "chat-activity"));
  if (message.role === "assistant" && message.state !== "running" && message.text) {
    const send = el("button", message.sent ? "In the outbox: " + (outboxStates[message.sent] || message.sent).toLowerCase() : "Send to main session");
    send.type = "button"; send.disabled = !!message.sent || !chat.main?.session;
    if (!chat.main?.session) send.title = "Bind this workspace to the main session first";
    send.onclick = async () => {
      send.disabled = true;
      try { await json("/api/outbox", {message: message.id}); } catch (error) { chatError = error.message; }
      await refreshChat();
    };
    item.append(send);
  }
  return item;
}
// A "[run · case · step]" reference in a message: shows the case and step, and opens them on click.
function referenceChip(runName, caseId, stepId, label) {
  const chip = el("button", null, "reference");
  chip.type = "button"; chip.title = label;
  chip.append(el("b", caseId), stepId ? " · " + stepId : "", el("span", runLabel(runName)));
  chip.onclick = () => openReference(runName, caseId, stepId);
  return chip;
}
function openReference(runName, caseId, stepId) {
  pin();
  ++generation;
  run = runName; current = caseId; step = stepId; stepChosen = !!stepId; message = ""; data = null; revealCase = true;
  render(true); refresh();
}
function targetLine() {
  const main = chat.main || {};
  if (!main.session) return "Not bound to a main session. Run `companion bind` from the main session to receive the outbox there.";
  const session = main.session.length > 18 ? main.session.slice(0, 9) + "…" + main.session.slice(-4) : main.session;
  return "Outbox goes to " + (main.agent || "the main session") + " " + session + ". " +
    (main.seen ? "Its hook last ran at " + chatTime(main.seen) + "." : "Its hook has not run yet; send any message there to check.");
}
function renderChat() {
  const key = JSON.stringify([chat, chatError, chatSending, chatLoaded]);
  if (key === chatRendered) return;
  chatRendered = key;
  const form = byId("chat-form"), list = byId("chat-messages");
  if (!chat.configured) {
    byId("chat-status").textContent = chatLoaded ? "Not set up" : "Connecting";
    byId("chat-simulators").textContent = "";
    list.replaceChildren(el("li", chatLoaded ? "This companion has no side chat. Add chat.json next to the catalog to name the agent CLI and the main session." : "", "chat-empty"));
    byId("outbox").hidden = true;
    form.hidden = chatLoaded;
    return;
  }
  form.hidden = false;
  byId("chat-status").textContent = chatError || (chat.agent || "Agent") + (chat.busy ? " is answering" : " is ready");
  byId("chat-target").textContent = targetLine();
  byId("chat-simulators").textContent = chat.simulators === "chat" ? "This answer holds the simulators until it ends, so Run waits." :
    chat.simulators === "run" ? "A run is using the simulators. The chat can read evidence but not drive them." : "";
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 48;
  const messages = chat.messages.map(chatMessage);
  if (!messages.length) messages.push(el("li", "Ask why a step did not pass, what a run shows, or ask the chat to look at the simulators. " +
    "It starts from the main session’s brief and this companion’s evidence.", "chat-empty"));
  list.replaceChildren(...messages);
  if (atEnd) list.scrollTop = list.scrollHeight;
  const outbox = byId("outbox"), open = chat.outbox.filter(entry => !["rejected", "done"].includes(entry.state));
  outbox.hidden = !chat.outbox.length;
  // Open while something still needs the main session, until the person opens or closes it.
  if (!outboxTouched && outbox.open !== open.length > 0) { settingOutbox = true; outbox.open = open.length > 0; }
  byId("outbox-count").textContent = open.length ? open.length + " open" : chat.outbox.length ? "all settled" : "";
  byId("outbox-items").replaceChildren(...chat.outbox.slice().reverse().map(entry => {
    const row = el("li");
    row.dataset.state = entry.state;
    const note = (entry.history || []).filter(change => change.note).at(-1);
    row.append(el("span", entry.title), el("small", outboxStates[entry.state] || entry.state));
    if (note) row.append(el("q", note.note, "outbox-note"));
    return row;
  }));
  byId("chat-send").disabled = !!chat.busy || chatSending;
  byId("chat-stop").hidden = !chat.busy;
}
byId("outbox").addEventListener("toggle", () => {
  if (settingOutbox) settingOutbox = false;
  else outboxTouched = true;
});
byId("chat-reference").onclick = () => {
  const input = byId("chat-input");
  const reference = run ? "[run " + run + " · case " + current + (step ? " · step " + step : "") + "]" :
    "case " + current + (step ? ", step " + step : "");
  const at = input.selectionStart ?? input.value.length;
  input.value = input.value.slice(0, at) + reference + " " + input.value.slice(input.selectionEnd ?? at);
  input.focus();
};
byId("chat-stop").onclick = async () => {
  try { await json("/api/chat/stop", {}); } catch (error) { chatError = error.message; }
  await refreshChat();
};
byId("chat-form").onsubmit = async event => {
  event.preventDefault();
  const input = byId("chat-input"), text = input.value.trim();
  if (!text || chatSending || chat.busy) return;
  chatSending = true; renderChat();
  try { await json("/api/chat", {text}); input.value = ""; }
  catch (error) { chatError = error.message; }
  finally { chatSending = false; await refreshChat(); }
};
byId("chat-input").onkeydown = event => {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) byId("chat-form").requestSubmit();
};

async function poll() { await Promise.all([refresh(), refreshChat()]); setTimeout(poll, 1000); }
poll();
