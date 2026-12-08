"use strict";
const byId = id => document.getElementById(id);
const initial = new URLSearchParams(location.hash.slice(1));
const initialView = initial.get("view") || "";
let run = initial.get("run") || "", current = initial.get("case") || "", step = initial.get("step") || "";
// A step picked by the person stays selected; otherwise each render picks the step that matters.
let stepChosen = initial.has("step");
let viewMode = initialView === "case" ? "case" : (initialView === "summary" ? "summary" : "case");
let follow = false, wasActiveRun = false, listing = {runs: [], catalog: {}, suite: {cases: {}}, targetPlatforms: {}, latest: {}, history: {}}, data = null;
let lastRender = "", lastStage = "", filter = "", firstLoad = true, revealCase = true;
let launching = false, stoppingRun = false, skippingRepair = false, savingReview = false, message = "";
let copyTimer = null, copyStatusText = "", lastCopyAnnouncement = "";
let pendingRun = sessionStorage.getItem("pendingRun") || "";
const states = {PASS: "Passed", FAIL: "Failed", BLOCKED: "Blocked", UNVERIFIED: "Needs review", NOT_RUN: "Not run"};
const stepStates = {...states, RUNNING: "Running", COMPLETED: "Completed", PENDING: "Pending"};
const reviews = {reviewed: "Reviewed", passed: "Matches expectation", failed: "Does not match"};
const PHASE_LABELS = {driver: "Driver", setup: "Setup", action: "Action", check: "Check", prepare: "Agent repair", output: "Script", evidence: "Evidence", finding: "Finding"};
const PASS_BOILERPLATE = new Set(["All declared checks matched.", "Pack runner exited with 0. See runner.log."]);
const ISSUE_HINTS = {
  FAIL: "Observed behavior differed from expectation. Inspect the step evidence and screenshot.",
  BLOCKED: "Prerequisite or action failed; target behavior was not verified.",
  UNVERIFIED: "Automated evidence was inconclusive. Human review is required."
};

function parseTimestamp(iso) {
  const ms = Date.parse(iso || "");
  return Number.isFinite(ms) ? ms : null;
}
function formatElapsed(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
}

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
function deviceKind(side) {
  const platform = suiteForCase().targets?.[side]?.platform ||
    (side === "watch" ? "watchos" : side === "mac" || side === "macos" ? "macos" : side === "ipad" ? "ipados" : "ios");
  if (platform === "macos") return "mac";
  if (platform === "ipados") return "ipad";
  if (platform === "watchos") return "watch";
  return "phone";
}
function targetsNoun() {
  const platforms = Object.values(listing.targetPlatforms || {});
  return platforms.includes("macos") ? "Targets" : "Simulators";
}
function evidence(file) { return "/evidence/" + encodeURIComponent(run) + "/" + encodeURIComponent(file); }
function link(label, file) {
  const item = el("a", label);
  item.href = evidence(file); item.target = "_blank"; item.rel = "noopener";
  return item;
}
function json(path, body) {
  return request(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
}

// Never pair historical evidence with definitions from today's catalog. The library
// still includes current cases so a new case can be selected without leaving the page.
function suiteForCase(id = current) {
  if (data?.suite?.cases?.[id]) return data.suite;
  return data?.events.some(e => e.case && e.case === id) ? {} : listing.suite;
}
function casesInRun() {
  const recorded = new Map((data?.events || []).filter(e => e.case && ['plan', 'case', 'result'].includes(e.kind))
    .map(e => [e.case, null]));
  for (const plan of (data?.events || []).filter(e => e.kind === 'plan')) recorded.set(plan.case, plan.title);
  const ids = new Set([...Object.keys(listing.suite.cases), ...Object.keys(data?.suite?.cases || {}), ...recorded.keys()]);
  return [...ids].map(id => {
    const def = data?.suite?.cases?.[id] || (!recorded.has(id) && listing.suite.cases[id]);
    return {case: id, ...def, title: def?.title || recorded.get(id) || id};
  });
}
function stepsInCase(rows) {
  const recorded = rows.filter(e => e.kind === "step");
  const plan = suiteForCase().cases?.[current]?.steps || [];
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
function selectSummary(targetRun) {
  pin();
  const destination = targetRun || run || listing.runs[0] || "";
  viewMode = destination ? "summary" : "case";
  message = "";
  if (destination === run && data) { render(true); return; }
  ++generation;
  run = destination; data = null; render(true); refresh();
}
function selectCase(id) {
  pin();
  viewMode = "case";
  const inRun = data?.events.some(e => e.kind === "plan" && e.case === id);
  const destination = inRun ? run : listing.latest?.[id]?.run || "";
  current = id; step = ""; stepChosen = false; message = "";
  if (destination === run) { render(true); return; }
  ++generation;
  run = destination; data = null; render(true); refresh();
}
function selectRun(name) {
  pin();
  if (!name) viewMode = "case";
  if (name === run) { render(true); return; }
  ++generation;
  run = name; data = null; step = ""; stepChosen = false; message = ""; render(true); refresh();
}
function selectStep(id) { pin(); viewMode = "case"; step = id; stepChosen = true; render(true); }
function move(delta) {
  if (viewMode !== "case") return;
  const steps = stepsInCase((data?.events || []).filter(e => e.case === current));
  const target = steps[steps.findIndex(s => s.step === step) + delta];
  if (target) selectStep(target.step);
}

function render(force = false) {
  const events = data?.events || [], plans = casesInRun();
  const active = events.filter(e => e.kind === "case").at(-1)?.case || events.find(e => e.kind === "plan")?.case;
  if (follow && active) current = active;
  if (!(run && !data) && !plans.some(p => p.case === current)) current = Object.keys(listing.catalog)[0] || plans[0]?.case || "";
  const rows = events.filter(e => e.case === current), steps = stepsInCase(rows);
  const verdict = rows.find(e => e.kind === "result");
  const finished = events.some(e => e.kind === "end") && rows.some(e => e.kind === "plan");
  if (follow || !stepChosen || !steps.some(s => s.step === step)) {
    if (!follow) stepChosen = false;
    step = defaultStep(steps, rows, verdict);
  }
  const inRun = rows.some(e => e.kind === "plan");
  const stepRunning = viewMode === "case" && inRun && current === active && !finished && !verdict;
  const tick = stepRunning || listing.repairing ? Math.floor(Date.now() / 1000) : 0;
  const key = JSON.stringify([listing, data, follow, viewMode, current, step, run, filter, launching, stoppingRun, skippingRepair, pendingRun, savingReview, message, copyStatusText, tick]);
  if (!force && key === lastRender) return;
  lastRender = key;
  const fragment = new URLSearchParams();
  if (run) fragment.set("run", run);
  if (viewMode === "summary" && run) {
    fragment.set("view", "summary");
  } else {
    fragment.set("view", "case");
    if (current) fragment.set("case", current);
    if (step && stepChosen) fragment.set("step", step);
  }
  history.replaceState(null, "", "#" + fragment.toString());
  const busy = !!listing.busy || launching || !!pendingRun;
  const plan = plans.find(p => p.case === current);
  const showSummary = viewMode === "summary" && !!run && !!data?.summary;
  byId("run-summary").hidden = !showSummary;
  byId("case-detail").hidden = showSummary;
  byId("back-to-summary").hidden = !listing.runs.length;
  const view = {events, plans, active, rows, steps, verdict, finished, busy, plan,
    runnable: Object.hasOwn(listing.catalog, current), inRun};
  renderMasthead(view);
  renderNavSummary(view);
  renderLibrary(view);
  if (showSummary) {
    renderRunSummary(view);
  } else {
    renderHead(view);
    renderTrack(view);
    renderStep(view);
    renderContext(view);
  }
}

function renderMasthead({busy, plans}) {
  byId("suite").textContent = listing.suite.title;
  byId("ticket").textContent = listing.suite.title.includes(listing.suite.ticket || "\u0000") ? "" : listing.suite.ticket || "";
  document.title = listing.suite.title + " · Simulator companion";
  const last = listing.lastAttempt, noun = targetsNoun(), nounLower = noun.toLowerCase();
  let status = noun + " are free";
  if (listing.chatHoldsSimulators) status = "The side chat is using the " + nounLower;
  else if (launching) status = "Starting a run";
  else if (stoppingRun) status = "Stopping the run";
  else if (listing.repairing) {
    // The run is waiting on an agent, not on the app: say so, with how long it has taken.
    const repair = listing.repairing, startedMs = parseTimestamp(repair.started);
    const elapsed = startedMs === null ? "" : " · " + formatElapsed((Date.now() - startedMs) / 1000) +
      (repair.timeout ? " of " + formatElapsed(repair.timeout) : "");
    status = (skippingRepair ? "Skipping agent repair" : "Agent repair (" + (repair.agent || "agent") + ") is building the starting state for " +
      repair.case + (repair.step ? " · " + repair.step : "")) + elapsed;
  }
  else if (last && !last.terminal) {
    const finishedCases = Object.keys(last.results || {}).length;
    status = "Run in progress" + (finishedCases ? ", " + finishedCases + " case" + (finishedCases > 1 ? "s" : "") + " finished" : "");
  } else if (busy) status = "Another run is using the " + nounLower;
  byId("session").textContent = status;
  byId("session").dataset.busy = String(busy);
  const available = Object.keys(listing.catalog).length;
  const stoppable = !!listing.stoppable;
  const stopBtn = byId("stop-run");
  stopBtn.hidden = !stoppable && !stoppingRun;
  stopBtn.disabled = stoppingRun || !stoppable;
  stopBtn.textContent = stoppingRun ? "Stopping…" : "Stop run";
  const skipBtn = byId("skip-repair");
  skipBtn.hidden = !listing.repairing || stoppingRun;
  skipBtn.disabled = skippingRepair;
  skipBtn.textContent = skippingRepair ? "Skipping…" : "Skip agent repair";
  skipBtn.title = "End the agent's attempt to build the starting state. The step stays blocked and the run goes on.";
  byId("start-all").disabled = busy || !available;
  const mode = listing.suite.cases[Object.keys(listing.catalog)[0]]?.method === 'headless' ? 'headless' : 'native';
  byId("start-all").textContent = available ? `Run all ${available} ${mode} cases` : 'No runnable cases';
  const repairOption = byId("agent-repair-option");
  repairOption.hidden = mode !== "native" || !available || !listing.repairAgent;
  byId("agent-repair").disabled = busy || repairOption.hidden;
  byId("live").hidden = follow || !last || last.terminal;
  const reviewed = plans.filter(p => listing.latest?.[p.case] ? listing.latest[p.case].review : listing.manualDone?.[p.case]).length;
  byId("summary").textContent = plans.length + " cases, " + available + " automated, " + reviewed + " reviewed";
}

function automated(plan) {
  return ['confirmed', 'derived'].includes(plan?.basis) &&
    (plan.method === 'headless' || (plan.method === 'simulator' && plan.steps?.length > 0));
}
function caseStatus(plan, events, active) {
  const id = plan.case, latest = listing.latest?.[id];
  const scheduled = events.some(e => e.kind === "plan" && e.case === id);
  const verdict = scheduled ? events.find(e => e.case === id && e.kind === "result") : null;
  const outcome = scheduled ? data?.reviewed?.[id] : latest?.review || listing.manualDone?.[id];
  if (outcome) return ["DONE", "Reviewed"];
  const status = verdict?.status || (!scheduled && latest?.status);
  if (status) return [status, states[status] || status];
  if (scheduled) return ["RUNNING", id === active ? (events.some(e => e.kind === "case") ? "Running" : "Preparing") : "Queued"];
  if (latest && listing.lastAttempt?.name === latest.run && !listing.lastAttempt.terminal) return ["RUNNING", "In progress"];
  if (plan.basis === "needs-decision") return ["DECISION", "Needs a decision"];
  if (automated(plan) && !Object.hasOwn(listing.catalog, id)) return ["OUT_OF_MODE", "Outside current mode"];
  return [Object.hasOwn(listing.catalog, id) ? "READY" : "MANUAL", ""];
}

function renderNavSummary() {
  const btn = byId("nav-summary");
  const activeRun = run || listing.runs[0] || "";
  btn.hidden = !activeRun;
  if (!activeRun) return;
  btn.setAttribute("aria-current", String(viewMode === "summary"));
  const summary = data?.summary;
  let badge = "", tone = "";
  if (summary && (!run || summary.run === activeRun)) {
    tone = summary.outcome || "";
    const c = summary.counts || {};
    if (!summary.terminal) badge = "In progress";
    else if (c.FAIL) badge = `${c.FAIL} failed`;
    else if (c.BLOCKED) badge = `${c.BLOCKED} blocked`;
    else if (c.UNVERIFIED) badge = `${c.UNVERIFIED} review`;
    else if (c.PASS) badge = c.total === c.PASS && summary.context?.scope === "all" ? `All ${c.PASS} passed` : `${c.PASS} passed`;
    else badge = summary.state || "";
  } else if (listing.lastAttempt?.name === activeRun) {
    const counts = Object.values(listing.lastAttempt.results || {});
    const fails = counts.filter(s => s === "FAIL").length;
    const blocked = counts.filter(s => s === "BLOCKED").length;
    if (!listing.lastAttempt.terminal) { tone = "RUNNING"; badge = "In progress"; }
    else if (fails) { tone = "FAIL"; badge = `${fails} failed`; }
    else if (blocked) { tone = "BLOCKED"; badge = `${blocked} blocked`; }
    else if (counts.length) { tone = "PASS"; badge = `${counts.length} passed`; }
  }
  btn.dataset.state = tone;
  const top = el("span", null, "summary-nav-top");
  top.append(el("strong", "Run summary"));
  if (badge) top.append(el("small", badge, "summary-nav-state"));
  const sub = el("span", runLabel(activeRun), "summary-nav-sub");
  btn.replaceChildren(top, sub);
  btn.onclick = () => selectSummary(activeRun);
}

function legacyCopy(text) {
  const previousFocus = document.activeElement;
  const field = Object.assign(document.createElement("textarea"), {value: text});
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try { return document.execCommand("copy"); }
  finally {
    field.remove();
    previousFocus?.focus({preventScroll: true});
  }
}

async function copyRunReport(runName) {
  let text = "";
  try {
    if (runName) {
      const resp = await fetch("/evidence/" + encodeURIComponent(runName) + "/reviewed-report.md");
      if (resp.ok) text = await resp.text();
    }
  } catch {}
  if (!text) { copyStatusText = 'Report unavailable'; render(true); return; }
  clearTimeout(copyTimer);
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    try { ok = legacyCopy(text); } catch { ok = false; }
  }
  let msg = ok ? "Copied" : "Copy failed";
  if (msg === lastCopyAnnouncement) msg += "\u00A0";
  lastCopyAnnouncement = msg;
  copyStatusText = msg;
  render(true);
  copyTimer = setTimeout(() => { copyStatusText = ""; render(true); }, 2000);
}

function renderRunSummary() {
  const container = byId("run-summary"), summary = data?.summary;
  if (!summary) { container.replaceChildren(); return; }
  const nodes = [];
  const latestRun = listing.runs[0] || "";
  if (run && latestRun && run !== latestRun) {
    const banner = el("div", null, "earlier");
    banner.setAttribute("role", "status");
    const back = el("button", "Show latest run");
    back.type = "button"; back.onclick = () => selectSummary(latestRun);
    banner.append(
      el("strong", "Earlier run, " + runLabel(run)),
      el("span", "A newer run exists (" + runLabel(latestRun) + "). Viewing historical evidence."),
      back
    );
    nodes.push(banner);
  }

  if (listing.runs.length > 1) {
    const strip = el("div", null, "summary-runs");
    strip.setAttribute("role", "group");
    strip.setAttribute("aria-label", "Recent runs");
    for (const [idx, name] of listing.runs.slice(0, 6).entries()) {
      const chip = el("button", null, "attempt");
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(name === run));
      chip.dataset.latest = String(idx === 0);
      chip.title = name;
      chip.append(el("span", runLabel(name), "attempt-time"));
      if (idx === 0) chip.append(el("span", "Latest", "attempt-tag"));
      chip.onclick = () => selectSummary(name);
      strip.append(chip);
    }
    nodes.push(strip);
  }

  const context = summary.context || {};
  const head = el("header", null, "summary-head");
  const badges = el("div", null, "summary-badges");
  const outcomePill = el("span", states[summary.outcome] || (summary.outcome === "RUNNING" ? "In progress" : summary.outcome), "status-pill");
  outcomePill.dataset.state = summary.outcome || "";
  badges.append(outcomePill);
  if (context.scopeLabel) {
    const scopePill = el("span", context.scopeLabel, "scope-pill");
    scopePill.dataset.scope = context.scope || "all";
    badges.append(scopePill);
  }
  head.append(badges, el("h2", summary.title || "Run summary", "summary-title"));

  const headline = el("p", summary.headline || "", "verdict-line summary-headline");
  headline.dataset.tone = summary.outcome || "";
  head.append(headline);

  const metaBits = [];
  if (summary.run) metaBits.push("Run " + runLabel(summary.run));
  if (summary.state) metaBits.push(summary.state);
  if (summary.durationSeconds !== null && summary.durationSeconds !== undefined) {
    metaBits.push("Duration " + formatElapsed(summary.durationSeconds));
  }
  const targetPairs = Object.entries(context.targets || {}).map(([side, info]) => {
    const label = info?.bundle || side;
    return info?.device ? `${side}: ${label} (${info.device})` : `${side}: ${label}`;
  });
  if (targetPairs.length) metaBits.push(targetPairs.join(" · "));
  if (context.head) metaBits.push("Commit " + context.head.slice(0, 10));
  if (metaBits.length) head.append(el("p", metaBits.join(" · "), "summary-meta"));
  if (context.catalogNotice) head.append(el('p', context.catalogNotice, 'notice'));

  const attention = (summary.cases || []).filter(c => ["FAIL", "BLOCKED", "UNVERIFIED"].includes(c.status));
  const passed = (summary.cases || []).filter(c => c.status === "PASS");
  const notRunInRun = (summary.cases || []).filter(c => c.status === "NOT_RUN");

  const actions = el("div", null, "summary-actions");
  if (attention.length) {
    const first = attention[0];
    const inspectBtn = el("button", "Inspect first issue →", "primary");
    inspectBtn.type = "button";
    inspectBtn.onclick = () => openReference(run, first.case, first.step || "");
    actions.append(inspectBtn);
  }
  const copyWrap = el("span", null, "copy-wrap");
  const copyBtn = el("button", "Copy reviewed report");
  copyBtn.type = "button";
  copyBtn.onclick = () => copyRunReport(run);
  const copyStatus = el("span", copyStatusText, "copy-status");
  copyStatus.setAttribute("role", "status");
  copyWrap.append(copyBtn, copyStatus);
  actions.append(copyWrap);
  if (summary.files?.report) actions.append(link("Original run report", "report.md"));
  const reviewed = link("Export reviewed report", "reviewed-report.md");
  reviewed.download = run + '-reviewed.md';
  actions.append(reviewed);
  if (summary.files?.launcher) actions.append(link("Runner output", "runner.log"));
  head.append(actions);
  nodes.push(head);

  if (summary.takeaway?.length) {
    const box = el("section", null, "takeaway");
    box.append(el("h3", "Verification conclusions"));
    const ul = el("ul", null, "takeaway-list");
    for (const line of summary.takeaway) ul.append(el("li", line));
    box.append(ul);
    nodes.push(box);
  }

  const buildCard = (item, isAttention) => {
    const card = el("article", null, "finding-card");
    card.dataset.state = item.status;
    const top = el("div", null, "finding-head");
    const badge = el("span", states[item.status] || item.status, "status-pill");
    badge.dataset.state = item.status;
    top.append(badge, el("b", item.case, "finding-id"), el("span", item.title, "finding-title"));
    const metaRight = el("div", null, "finding-right");
    if (item.step) {
      const pos = item.stepIndex && item.stepCount ? `Step ${item.stepIndex}/${item.stepCount}` : item.step;
      metaRight.append(el("span", pos, "finding-meta"));
    }
    if (item.durationSeconds !== null && item.durationSeconds !== undefined) {
      metaRight.append(el("span", formatElapsed(item.durationSeconds), "finding-meta"));
    }
    if (item.reviewLabel) {
      metaRight.append(el("span", item.reviewLabel, "finding-review"));
    }
    const inspect = el("button", isAttention ? "Inspect step →" : "Inspect →", "finding-inspect");
    inspect.type = "button";
    inspect.onclick = () => openReference(run, item.case, item.step || "");
    metaRight.append(inspect);
    top.append(metaRight);
    card.append(top);

    if (isAttention) {
      if (ISSUE_HINTS[item.status]) card.append(el("p", ISSUE_HINTS[item.status], "finding-hint"));
      if (item.action) {
        const actRow = el("p", null, "finding-detail");
        actRow.append(el("strong", "Action: "), item.action);
        card.append(actRow);
      }
      if (item.expected) {
        const expRow = el("p", null, "finding-detail");
        expRow.append(el("strong", "Expected: "), item.expected);
        card.append(expRow);
      }
      const obsRow = el("p", null, "finding-detail");
      obsRow.append(el("strong", "Observed: "), item.conclusion);
      card.append(obsRow);
    } else {
      const obsRow = el("p", null, "finding-detail");
      obsRow.dataset.source = item.conclusionSource || "";
      obsRow.append(el("strong", "Observed: "), item.conclusion);
      card.append(obsRow);
    }

    if (item.findings?.length) {
      const statusMarks = {pass: "✓", unverified: "?", fail: "✗", blocked: "!", info: "·"};
      const fl = el("ul", null, "finding-list");
      for (const f of item.findings) {
        const li = el("li");
        const badgeText = statusMarks[f.status] || (f.status || "info").toUpperCase();
        const st = el("span", badgeText, "finding-tag");
        st.dataset.state = ({pass: "PASS", fail: "FAIL", blocked: "BLOCKED", unverified: "UNVERIFIED"})[f.status] || "";
        const txt = f.behavior && f.observed && !f.observed.startsWith(f.behavior) ? `${f.behavior}: ${f.observed}` : (f.observed || f.behavior);
        const body = el("span", txt, "finding-item-text");
        if ((f.status === "fail" || f.status === "unverified") && f.expected) {
          body.append(el("span", ` (Expected: ${f.expected})`, "finding-item-expected"));
        }
        li.append(st, body);
        fl.append(li);
      }
      card.append(fl);
    }

    if (isAttention || item.review) {
      const reviewRow = el("div", null, "finding-review-actions");
      const addBtn = (label, outcome, tone = "") => {
        const btn = el("button", label);
        btn.type = "button";
        btn.disabled = savingReview;
        if (tone) btn.dataset.tone = tone;
        btn.onclick = () => saveReview(run, outcome, item.case);
        reviewRow.append(btn);
      };
      if (item.review) {
        addBtn("Reopen review", null);
      } else if (item.status === "UNVERIFIED") {
        addBtn("Matches expectation", "passed");
        addBtn("Does not match", "failed", "FAIL");
      } else if (item.status !== "NOT_RUN") {
        addBtn("Mark as reviewed", "reviewed");
      }
      if (reviewRow.childElementCount) card.append(reviewRow);
    }

    const shots = (item.images || []).slice(0, 3);
    const evFiles = item.evidenceFiles || [];
    const notes = item.notes || [];
    if (shots.length || evFiles.length || notes.length) {
      const evWrap = el("div", null, "finding-evidence");
      if (shots.length) {
        const thumbs = el("div", null, "card-thumbs");
        for (const shot of shots) {
          const anchor = link("", shot.file);
          const img = el("img");
          img.src = anchor.href;
          img.alt = `${item.case} ${shot.side} screenshot`;
          img.loading = "lazy";
          anchor.append(img);
          thumbs.append(anchor);
        }
        evWrap.append(thumbs);
      }
      if (evFiles.length || notes.length) {
        const links = el("div", null, "finding-links");
        for (const ev of evFiles) links.append(link(ev.label, ev.file));
        for (const note of notes) links.append(el("span", note, "finding-note"));
        evWrap.append(links);
      }
      card.append(evWrap);
    }
    return card;
  };

  if (attention.length) {
    const sec = el("section", null, "summary-section");
    sec.append(el("h3", `Needs attention (${attention.length})`));
    for (const group of (summary.issueGroups || []).filter(g => g.count >= 2)) {
      const callout = el("div", null, "issue-group-banner");
      callout.dataset.state = group.status;
      callout.append(
        el("strong", `${states[group.status] || group.status} · ${group.count} cases share this cause (${group.cases.join(", ")})`),
        el("p", group.reason),
        el("p", group.actionHint, "issue-group-hint")
      );
      sec.append(callout);
    }
    const list = el("div", null, "finding-cards");
    for (const item of attention) list.append(buildCard(item, true));
    sec.append(list);
    nodes.push(sec);
  }

  if (passed.length) {
    const sec = el("section", null, "summary-section");
    sec.append(el("h3", `Verified (${passed.length})`));
    const list = el("div", null, "finding-cards");
    for (const item of passed) list.append(buildCard(item, false));
    sec.append(list);
    nodes.push(sec);
  }

  const unrunAuto = summary.unrunAutomated || [];
  const manualCases = summary.manualCases || [];
  const cov = summary.coverage || [];
  const excluded = summary.excludedByMode || [];
  if (notRunInRun.length || unrunAuto.length || excluded.length || manualCases.length || cov.length) {
    const sec = el("section", null, "summary-section");
    sec.append(el("h3", "Coverage boundaries"));
    const grid = el("div", null, "boundary-grid");

    const addBoundaryGroup = (heading, items, onPick) => {
      if (!items.length) return;
      const block = el("div", null, "boundary-block");
      block.append(el("h4", heading));
      const ul = el("ul", null, "boundary-list");
      for (const item of items) {
        const li = el("li");
        const btn = el("button", null, "boundary-link");
        btn.type = "button";
        btn.append(el("b", item.case), el("span", item.title));
        const extra = item.reason || item.reviewLabel || item.method || (item.status === "NOT_RUN" ? "Not run" : "");
        if (extra) btn.append(el("small", extra));
        btn.onclick = () => onPick(item);
        li.append(btn);
        ul.append(li);
      }
      block.append(ul);
      grid.append(block);
    };

    addBoundaryGroup("Stopped / not finished in this run", notRunInRun, item => openReference(run, item.case, item.step || ""));
    const openRunGuide = item => openReference(run, item.case, '');
    addBoundaryGroup("Automated cases not in this run", unrunAuto, openRunGuide);
    addBoundaryGroup("Not selected in this mode", excluded, openRunGuide);
    addBoundaryGroup("Manual & separate checks", manualCases, openRunGuide);

    if (cov.length) {
      const block = el("div", null, "boundary-block");
      block.append(el("h4", "Code coverage map"));
      const ul = el("ul", null, "boundary-list");
      for (const entry of cov) {
        const li = el("li", null, "coverage-row");
        li.append(el("code", entry.change));
        const chips = el("span", null, "coverage-chips");
        for (const c of entry.cases || []) {
          const chip = el("button", `${c.case}: ${c.status}`, "coverage-chip");
          chip.type = "button";
          chip.dataset.state = c.status;
          chip.onclick = () => openRunGuide(c);
          chips.append(chip);
        }
        li.append(chips);
        ul.append(li);
      }
      block.append(ul);
      grid.append(block);
    }

    sec.append(grid);
    nodes.push(sec);
  }

  container.replaceChildren(...nodes);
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
    button.setAttribute("aria-current", String(viewMode === "case" && current === plan.case));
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
  if (verdict?.status === "PASS") {
    const base = "Passed all " + steps.length + " steps.";
    const detail = (verdict.detail || "").trim();
    return ["PASS", detail && !PASS_BOILERPLATE.has(detail) ? base + " " + detail : base];
  }
  if (verdict?.status === "UNVERIFIED") return ["UNVERIFIED", "Needs your review" + at + ". " + (verdict.detail || "")];
  if (verdict?.status === "NOT_RUN") return ["NOT_RUN", "Not run. " + (verdict.detail || "")];
  if (verdict) return [verdict.status, (states[verdict.status] || verdict.status) + at + ". " + (verdict.detail || "")];
  if (inRun && current === active && !finished) {
    if (!recorded.length) {
      const latestObs = events.filter(e => !e.case && e.kind === "observed").at(-1);
      const t = parseTimestamp(latestObs?.time);
      const elapsed = t !== null ? " (" + Math.max(0, Math.round((Date.now() - t) / 1000)) + "s)" : "";
      return ["RUNNING", (latestObs ? "Preparing · " + latestObs.detail : "Preparing the simulators.") + elapsed];
    }
    const activeStepId = recorded.at(-1).step;
    const stepIdx = steps.findIndex(s => s.step === activeStepId) + 1;
    const latestStepObs = rows.filter(e => e.kind === "observed" && e.step === activeStepId).at(-1);
    if (latestStepObs) {
      const t = parseTimestamp(latestStepObs.time);
      const elapsed = t !== null ? " (" + Math.max(0, Math.round((Date.now() - t) / 1000)) + "s)" : "";
      return ["RUNNING", "Running step " + stepIdx + " of " + steps.length + " · " + latestStepObs.detail + elapsed];
    }
    return ["RUNNING", "Running step " + stepIdx + " of " + steps.length + "."];
  }
  if (inRun) return ["RUNNING", "Queued in this run."];
  const boundary = data?.summary?.notInRun.find(item => item.case === current);
  if (boundary) return ["", boundary.reason || "Not executed in this run. Open the current case guide for the latest definition."];
  if (plan?.basis === "needs-decision") return ["DECISION", "Waiting for a product decision before it can be tested."];
  if (runnable) return ["", "Not run yet. " + steps.length + " steps, " + steps.filter(s => s.setup).length + " of them setup."];
  if (automated(plan)) return ["", "This automated case is outside the current run mode."];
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
  rerun.textContent = (listing.history?.[current] || []).length ? "Run again (current catalog)" : "Run this case";
  renderReview(view);
  byId("notice").textContent = message || listing.catalogError || data?.summary?.context?.catalogNotice || (data?.state === "Stopped" ?
    "The run was stopped." : data?.state === "Could not start" || data?.state?.includes("Interrupted") ?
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
  const guide = el("button", "Current case guide", "attempt guide");
  guide.type = "button"; guide.setAttribute("aria-pressed", String(!run));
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
  const manual = !run && !runnable && !inRun && !automated(plan);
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
  list.hidden = steps.length < 2;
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

function renderStep({events, steps, rows, verdict, finished, plan, inRun, active}) {
  const index = steps.findIndex(s => s.step === step), item = steps[index];
  const state = item ? stepState(item, rows, verdict, finished) : "";
  byId("step").hidden = !current;
  byId("step-position").textContent = item ?
    "Step " + (index + 1) + " of " + steps.length + (item.setup ? ", setup" : "") + (state ? ". " + stepStates[state] + "." : "") : "";
  byId("step-position").dataset.state = state;
  byId("action").textContent = item?.action || plan?.action || plan?.title || "";
  byId("expected").textContent = item?.expected || plan?.expected || "See the case guide.";
  const result = verdict && (verdict.step === step || !steps.some(s => s.step === verdict.step));
  byId("result").hidden = !result;
  byId("result").dataset.state = verdict?.status || "";
  byId("result-state").textContent = result ? "Runner result: " + (states[verdict.status] || verdict.status) : "";
  byId("result-detail").textContent = result ? verdict.detail || "" : "";
  const recorded = rows.filter(e => e.kind === "step");
  const prepActive = inRun && current === active && !finished && !verdict && !recorded.length;
  const observed = prepActive ? events.filter(e => !e.case && e.kind === "observed")
    : rows.filter(e => e.kind === "observed" && e.step === step);
  const originIso = prepActive ? events.find(e => e.kind === "run")?.time
    : (recorded.find(e => e.step === step)?.time || rows.find(e => e.kind === "case")?.time);
  const originMs = parseTimestamp(originIso);
  const logBox = byId("observations");
  const nearBottom = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 36;
  const activeRun = state === "RUNNING" || prepActive;
  logBox.replaceChildren(...observed.map((e, idx) => {
    const li = el("li", null, "obs-row");
    if (e.phase) li.dataset.phase = e.phase;
    const isCurrent = activeRun && idx === observed.length - 1;
    li.dataset.active = String(isCurrent);
    const tMs = parseTimestamp(e.time);
    if (tMs !== null) {
      const timeEl = el("time", originMs !== null ? formatElapsed((tMs - originMs) / 1000) : chatTime(e.time), "obs-time");
      timeEl.title = new Date(tMs).toLocaleTimeString();
      li.append(timeEl);
    }
    if (e.phase) {
      li.append(el("span", PHASE_LABELS[e.phase] || e.phase, "obs-phase"));
    }
    const textEl = el("span", null, "obs-text");
    const detail = e.detail || "";
    if (e.file && run) {
      const pos = detail.indexOf(e.file);
      if (pos >= 0) {
        textEl.append(detail.slice(0, pos), link(e.file, e.file), detail.slice(pos + e.file.length));
      } else {
        textEl.append(detail, detail ? " " : "", link(e.file, e.file));
      }
    } else {
      textEl.textContent = detail;
    }
    li.append(textEl);
    if (isCurrent && tMs !== null) {
      const secs = Math.max(0, Math.round((Date.now() - tMs) / 1000));
      li.append(el("span", "running " + secs + "s", "obs-live"));
    }
    return li;
  }));
  if (activeRun && nearBottom) logBox.scrollTop = logBox.scrollHeight;
  renderStage(steps, rows);
}

function renderStage(steps, rows) {
  const images = rows.filter(e => e.kind === "image");
  const suite = suiteForCase();
  const targets = Object.keys(suite.targets || {});
  const headless = suite.cases?.[current]?.method === "headless" || images.some(e => e.side === "headless");
  const sides = headless ? ["headless"] : targets.length ? targets : [...new Set(images.map(e => e.side))];
  const kinds = headless ? ["headless"] : sides.map(deviceKind);
  const here = images.filter(e => e.step === step);
  const elsewhere = [...new Set(images.filter(e => e.step !== step).map(e => e.step))];
  const key = JSON.stringify([run, step, sides, kinds, here.map(e => e.file), elsewhere]);
  if (key === lastStage) return;
  lastStage = key;
  const stage = byId("stage");
  // A manual case never records screenshots, so an empty stage would only take space.
  stage.hidden = !sides.length || (!images.length && !Object.hasOwn(listing.catalog, current));
  const devices = sides.map((side, idx) => {
    const shot = here.find(e => e.side === side);
    const kind = kinds[idx];
    const figure = el("figure", null, "device " + kind);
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

function renderContext({plan, runnable, steps, rows, verdict, finished, inRun}) {
  const suite = suiteForCase();
  const decision = suite.decisions?.[plan?.decision];
  const facts = [plan?.precondition || suite.precondition,
    decision?.question && (decision.answer ? "Decision: " + decision.question + " " + decision.answer : "Open question: " + decision.question),
    plan?.source && "Source: " + plan.source,
    !inRun && !runnable && !decision && "Not runnable in the current catalog mode."].filter(Boolean);
  byId("prereq").replaceChildren(...facts.map(fact => el("span", fact)));
  const links = [];
  if (data?.report) links.push(link("Original run report", "report.md"));
  if (data?.launcher) links.push(link("Runner output", "runner.log"));
  byId("links").replaceChildren(...links);
  const list = byId("step-list"), focused = list.contains(document.activeElement) ? document.activeElement.dataset.step : undefined;
  list.parentElement.hidden = !steps.some(item => item.action);
  list.replaceChildren(...steps.map((item, index) => {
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
      follow = !!list.busy && !initial.has("run") && initialView !== "case" && initialView !== "summary";
      // A link to a case without a run opens its latest run, as choosing it in the list does.
      if (!initial.has("run") && initialView === "case" && current && list.latest?.[current]) run = list.latest[current].run;
      if (initialView === "case") viewMode = "case";
      else if (follow) viewMode = "case";
      else if (list.runs.length) viewMode = "summary";
      else viewMode = "case";
      firstLoad = false;
    }
    const name = follow ? list.runs[0] || "" : (list.runs.includes(run) ? run : (viewMode === "summary" ? list.runs[0] || "" : ""));
    const snapshot = name ? await request("/api/runs/" + encodeURIComponent(name)) : null;
    if (id !== generation) return;
    const isTerminal = !!(snapshot && (snapshot.summary?.terminal || snapshot.events?.some(e => e.kind === "end")));
    if (follow && wasActiveRun && isTerminal) {
      follow = false;
      viewMode = "summary";
    }
    wasActiveRun = !!(name && snapshot && !isTerminal);
    if (name && !current) current = snapshot?.events.find(e => e.kind === "plan")?.case || "";
    if (pendingRun && list.runs.includes(pendingRun) && list.lastAttempt &&
        (list.lastAttempt.name !== pendingRun || list.lastAttempt.terminal)) {
      pendingRun = ""; sessionStorage.removeItem("pendingRun");
    }
    if (list.activeRun !== listing.activeRun) stoppingRun = false;
    if (list.repairing?.id !== listing.repairing?.id) skippingRepair = false;
    listing = list; run = name; data = snapshot; render(); renderChat();
  } catch (error) { if (id === generation) byId("notice").textContent = error.message; }
}

async function start(selection) {
  if (launching || pendingRun || listing.busy) return;
  const option = byId("agent-repair");
  const agentRepair = !option.disabled && option.checked;
  if (agentRepair && !window.confirm(`Allow ${listing.repairAgent} to read this run's evidence and drive live test targets if setup is blocked?`)) return;
  option.checked = false;
  launching = true; viewMode = "case"; message = ""; render(true);
  try {
    const result = await json("/api/start", {...selection, agentRepair, afterRun: listing.runs[0] || ""});
    pendingRun = result.run; sessionStorage.setItem("pendingRun", pendingRun);
    run = result.run; follow = true; viewMode = "case"; step = ""; stepChosen = false; await refresh();
  } catch (error) { message = error.message; await refresh(); }
  finally { launching = false; render(true); }
}
async function stopRun() {
  const active = listing.activeRun;
  if (stoppingRun || !active) return;
  stoppingRun = true; message = ""; render(true);
  try {
    await json("/api/stop", {run: active});
    await refresh();
  } catch (error) {
    stoppingRun = false;
    message = error.message;
    await refresh();
  }
}
async function skipRepair() {
  const repair = listing.repairing;
  if (skippingRepair || !repair) return;
  skippingRepair = true; message = ""; render(true);
  try {
    await json("/api/skip-repair", {run: repair.run, repair: repair.id});
    await refresh();
  } catch (error) {
    skippingRepair = false;
    message = error.message;
    await refresh();
  }
}
async function saveReview(scope, outcome, caseId = current) {
  if (savingReview) return;
  pin();
  savingReview = true; message = ""; render(true);
  try { await json("/api/review", {run: scope, case: caseId, outcome}); await refresh(); }
  catch (error) { message = error.message; }
  finally { savingReview = false; render(true); }
}
byId("live").onclick = () => { follow = true; viewMode = "case"; message = ""; step = ""; stepChosen = false; refresh(); };
byId("back-to-summary").onclick = () => selectSummary(run || listing.runs[0] || "");
byId("stop-run").onclick = stopRun;
byId("skip-repair").onclick = skipRepair;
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
let chatError = "", chatFetchError = "", chatSending = false, chatUpdating = false, chatRendered = "";
let chatGeneration = 0, outboxTouched = false, settingOutbox = false;
const runBusyForChat = () => !!(listing.busy || listing.stoppable || launching || pendingRun);
const chatStates = {running: "Answering", failed: "Failed", stopped: "Stopped"};
const outboxStates = {pending: "Arrives with your next message to the main session", delivered: "Delivered to the main session",
  approved: "Approved", rejected: "Rejected", done: "Done"};
async function refreshChat() {
  const id = ++chatGeneration;
  try {
    const next = await request("/api/chat");
    if (id !== chatGeneration) return;
    chat = next; chatFetchError = ""; chatLoaded = true;
  } catch (error) {
    if (id === chatGeneration) chatFetchError = error.message;
  }
  renderChat();
}
async function chatAction(path, body) {
  if (chatUpdating) return;
  chatUpdating = true; chatError = ""; renderChat();
  try { await json(path, body); }
  catch (error) { chatError = error.message; }
  finally { chatUpdating = false; await refreshChat(); }
}
function chatDetail(title, key, ...children) {
  const details = el("details", null, "chat-detail");
  details.dataset.chatDisclosure = key;
  details.append(el("summary", title), ...children);
  return details;
}
function contextUsed(message) {
  const context = message.context, lines = el("ul");
  const add = text => lines.append(el("li", text));
  add(`${context.mode === "ask" ? "Ask" : "Operate"} · ${context.agent}`);
  if (context.briefPath) add("Brief: " + context.briefPath + (context.briefMtime ? " · " + context.briefMtime : " · not available"));
  add("Files changed since brief: " + ((context.changedFiles || []).join("; ") || "none included"));
  if (context.engineStatus?.length) add("Engine Git status: " + context.engineStatus.join("; "));
  for (const {run, case: caseId, step} of context.references || []) {
    const row = el("li"); row.append(referenceChip(run, caseId, step, "Referenced evidence")); lines.append(row);
  }
  if (context.pageGuideHash) add("Page guide SHA-256: " + context.pageGuideHash);
  if (context.outboxCount != null) add("Outbox items: " + context.outboxCount);
  add("Sections: " + ((context.sections || []).join(", ") || "no context assembled"));
  return chatDetail("Context used", message.id + "-context", lines);
}
const proposalStates = {pending: "Pending", rejected: "Rejected", applied: "Applied",
  publishing: "Publication interrupted — check the file and outbox before making more edits",
  "applied-unreported": "Applied, but the outbox item could not be recorded"};
function proposalCard(turn, change) {
  const card = el("section", null, "proposal-card");
  const details = chatDetail("Preview complete file", turn + "-" + change.id, el("pre", change.content));
  card.append(el("b", change.path), el("p", change.reason), details,
    el("small", proposalStates[change.status] || change.status));
  if (change.status === "pending") {
    const actions = el("div", null, "proposal-actions");
    const apply = el("button", "Apply"), reject = el("button", "Reject");
    apply.type = reject.type = "button";
    apply.disabled = chatUpdating || chat.busy || runBusyForChat() || !chat.main?.session;
    reject.disabled = chatUpdating;
    apply.onclick = () => {
      if (change.requiresApproval && !window.confirm("Apply this catalog proposal? It changes the case definitions used by future runs.")) return;
      chatAction("/api/chat/proposals/apply", {turn, change: change.id, catalogConfirmed: change.requiresApproval});
    };
    reject.onclick = () => chatAction("/api/chat/proposals/reject", {turn, change: change.id});
    if (change.requiresApproval) card.append(el("small", "Catalog change · extra confirmation required"));
    actions.append(apply, reject); card.append(actions);
  }
  return card;
}
function chatTime(value) { return value ? new Date(value).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : ""; }
function chatMessage(message) {
  const item = el("li", null, "chat-message"), head = el("p", null, "chat-meta");
  item.dataset.role = message.role; item.dataset.state = message.state || "";
  head.append(el("b", message.role === "user" ? "You" : message.role === "summary" ? "Summary of earlier messages" : message.agent || chat.agent || "Agent"),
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
  if (message.context) item.append(contextUsed(message));
  if (message.proposalNote) item.append(el("p", message.proposalNote, "chat-warning"));
  if (message.proposals) {
    item.append(el("b", message.proposals.summary));
    item.append(...message.proposals.changes.map(change => proposalCard(message.id, change)));
  }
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
    send.disabled ||= chatUpdating;
    send.onclick = () => chatAction("/api/outbox", {message: message.id});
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
  viewMode = "case";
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
  const runBusy = runBusyForChat();
  const key = JSON.stringify([chat, chatError, chatFetchError, chatSending, chatUpdating, chatLoaded, runBusy]);
  if (key === chatRendered) return;
  chatRendered = key;
  const form = byId("chat-form"), list = byId("chat-messages");
  const modeSwitch = byId("chat-mode-switch"), modeLabel = byId("chat-mode");
  const ask = chat.mode === "ask";
  modeSwitch.hidden = !chat.configured;
  modeSwitch.textContent = ask ? "Switch to Operate" : "Switch to Ask";
  modeSwitch.disabled = chat.busy || chatSending || chatUpdating || runBusy;
  modeLabel.className = chat.configured && !ask ? "chat-warning" : "chat-note";
  modeLabel.textContent = !chat.configured ? "" : ask ? "Ask · read-only, answers from the brief and evidence" :
    "Operate · can drive targets and edit companion scripts";
  byId("chat-configure").textContent = chatLoaded && !chat.askAvailable ? (chat.askError ||
    "Set chat.readOnlyCommand in companion.json to configure Ask.") :
    chat.configured && !ask && !chat.operateAvailable ? "Set chat.command in companion.json to use Operate." : "";
  if (!chat.configured) {
    byId("chat-status").textContent = chatFetchError || (chatLoaded ? "Not set up" : "Connecting");
    byId("chat-simulators").textContent = "";
    list.replaceChildren(el("li", chatLoaded ? "This workspace has no side chat command set up in companion.json." : "", "chat-empty"));
    byId("outbox").hidden = true;
    form.hidden = chatLoaded;
    return;
  }
  form.hidden = false;
  const available = ask ? chat.askAvailable : chat.operateAvailable;
  byId("chat-status").textContent = chatError || chatFetchError || (chat.stopping ? "Stopping…" :
    chat.busy ? (chat.agent || "Agent") + " is answering" : available ? (chat.agent || "Agent") + " is ready" : "Unavailable");
  byId("chat-target").textContent = chat.outboxError || targetLine();
  const nounLower = targetsNoun().toLowerCase();
  byId("chat-simulators").textContent = chat.simulators === "chat" ? "This answer holds the " + nounLower + " until it ends, so Run waits." :
    chat.simulators === "run" ? "A run is using the " + nounLower + ". The chat can read evidence but not drive them." : "";
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 48;
  const openDisclosures = new Set([...list.querySelectorAll("details[open][data-chat-disclosure]")].map(node => node.dataset.chatDisclosure));
  const messages = chat.messages.map(chatMessage);
  if (!messages.length) messages.push(el("li", "Ask about the page, why a step did not pass, or what a run shows. " +
    (ask ? "Ask can propose companion script changes for you to review." : "Operate can also use the live targets."), "chat-empty"));
  list.replaceChildren(...messages);
  for (const details of list.querySelectorAll("details[data-chat-disclosure]")) {
    details.open = openDisclosures.has(details.dataset.chatDisclosure);
  }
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
  byId("chat-send").disabled = !available || !!chat.busy || chatSending || chatUpdating;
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
byId("chat-mode-switch").onclick = () => {
  const mode = chat.mode === "ask" ? "operate" : "ask";
  const warning = mode === "operate" ? "Switch to Operate? The side chat can drive live targets and edit companion scripts." :
    "Switch to Ask? The side chat will be read-only.";
  if (window.confirm(warning)) chatAction("/api/chat/mode", {mode, confirmed: true});
};
byId("chat-stop").onclick = async () => {
  chatError = "";
  try { await json("/api/chat/stop", {}); } catch (error) { chatError = error.message; }
  await refreshChat();
};
byId("chat-form").onsubmit = async event => {
  event.preventDefault();
  const input = byId("chat-input"), text = input.value.trim();
  if (!text || byId("chat-send").disabled) return;
  chatSending = true; chatError = ""; renderChat();
  try {
    await json("/api/chat", {text});
    ++chatGeneration;
    chat = {...chat, busy: true}; input.value = ""; renderChat();
  } catch (error) { chatError = error.message; }
  finally { chatSending = false; await refreshChat(); }
};
byId("chat-input").onkeydown = event => {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) byId("chat-form").requestSubmit();
};

async function poll() { await Promise.all([refresh(), refreshChat()]); setTimeout(poll, 1000); }
poll();
