/* Shaadi seating solver: frontend. Vanilla JS, no build step.
 *
 * Data flow: the page holds the wedding (`state.problem`) and the current plan
 * (`state.plan`: household id -> table id). Planning and re-planning go to the API as
 * jobs (POST, then poll). The server returns the plan, an independent rule check, and
 * for late RSVPs a diff of who moved and why.
 */
(() => {
  "use strict";

  const API = ((window.SEATING_CONFIG && window.SEATING_CONFIG.API_BASE) || "").replace(/\/$/, "");
  const S = 20; // pixels per metre in the floor plan
  const NS = "http://www.w3.org/2000/svg";
  const MOVE_PENALTY = 500; // reward per guest who stays at their table: higher means fewer moves
  const STEP_TEXT = {
    queued: "Starting",
    validate: "Checking the rules",
    "solve:primary": "Finding the best seating",
    "solve:minimal": "Finding the smallest change",
    "solve:scratch": "Comparing with a full re-plan",
    explain: "Double-checking every rule",
    done: "Done",
  };
  const FLAG_COLORS = ["#d6452a", "#7a3fb0", "#0f7a8a"];

  const state = {
    problem: null, // the wedding as the planner defined it (without solver side effects)
    view: null, // the same wedding with rule side effects applied, from the last result
    lateExample: null,
    plan: null, // household id -> table id
    result: null, // last job result
    arrows: [], // moves from the last re-plan
    newIds: new Set(),
    selected: null,
    tab: "summary",
    busy: false,
    pendingRules: false,
    parse: null, // last /api/parse response
    lateForm: { name: "Kapoor household (late RSVP)", adults: 2, children: 2, elders: 2, chairs: 1 },
    lateSeq: 0,
  };

  // ---- helpers ------------------------------------------------------------------------------
  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;

  function svg(tag, attrs, ...kids) {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== undefined && v !== null) e.setAttribute(k, v);
    for (const k of kids.flat()) if (k) e.append(k);
    return e;
  }

  async function api(path, opts = {}) {
    let res;
    try {
      res = await fetch(API + path, {
        method: opts.method || "GET",
        headers: opts.body ? { "Content-Type": "application/json" } : undefined,
        body: opts.body ? JSON.stringify(opts.body) : undefined,
      });
    } catch (e) {
      throw new Error("Can't reach the planner service. Check that the API is running and that config.js points to it.");
    }
    if (!res.ok) {
      let detail = res.statusText;
      try {
        const j = await res.json();
        detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
      } catch (_) { /* keep statusText */ }
      throw new Error(`The planner service said no (${res.status}): ${detail}`);
    }
    return res.json();
  }

  class JobError extends Error {
    constructor(job) {
      super(job.error || "The job failed");
      this.errors = job.errors && job.errors.length ? job.errors.map((e) => e.message) : [job.error || "The job failed"];
    }
  }

  async function runJob(path, body) {
    setBusy(true, STEP_TEXT.queued);
    try {
      const { job_id } = await api(path, { method: "POST", body });
      const deadline = Date.now() + 4 * 60 * 1000;
      while (Date.now() < deadline) {
        await sleep(600);
        const job = await api(`/api/jobs/${job_id}`);
        setBusy(true, STEP_TEXT[job.step] || "Working");
        if (job.status === "DONE") return job.result;
        if (job.status === "FAILED") throw new JobError(job);
      }
      throw new Error("The planner is taking too long. Try again with fewer changes.");
    } finally {
      setBusy(false);
    }
  }

  function setBusy(on, text) {
    state.busy = on;
    const box = $("#status");
    box.hidden = !on;
    if (on) $("#status-text").textContent = text || "Working";
    for (const id of ["btn-plan", "btn-csv"]) $("#" + id).disabled = on || (id === "btn-csv" && !state.plan) || !state.problem;
    document.querySelectorAll("#panel button, #table-card button").forEach((b) => (b.disabled = on && !b.dataset.keep));
  }

  function showBanner(messages, kind) {
    const b = $("#banner");
    if (!messages || !messages.length) { b.hidden = true; return; }
    b.className = "banner" + (kind === "info" ? " info" : "");
    b.hidden = false;
    b.innerHTML = messages.length === 1 ? esc(messages[0]) : `Couldn't plan that:<ul>${messages.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>`;
  }

  // ---- derived data ---------------------------------------------------------------------------
  const world = () => state.view || state.problem;
  const partyMap = () => Object.fromEntries(world().parties.map((p) => [p.id, p]));
  const tableMap = () => Object.fromEntries(world().venue.tables.map((t) => [t.id, t]));
  const partiesAt = (tid) => (state.plan ? world().parties.filter((p) => state.plan[p.id] === tid) : []);
  const unitsAt = (tid) => partiesAt(tid).reduce((n, p) => n + p.units, 0);
  const guestsAt = (tid) => partiesAt(tid).reduce((n, p) => n + p.size, 0);

  function comfortWord(t) {
    const w = t.comfort >= 0.8 ? "warm" : t.comfort >= 0.55 ? "mild" : "cool";
    return t.draught > world().policy.draught_limit ? `${w} but draughty` : `${w}, out of the draught`;
  }

  function separatePairs() {
    const w = world();
    const gp = {};
    w.parties.forEach((p) => p.guests.forEach((g) => (gp[g.id] = { party: p.id, name: g.name })));
    const pm = partyMap();
    const resolve = (ref) => (pm[ref] ? { party: ref, name: pm[ref].name } : gp[ref]);
    return w.constraints
      .filter((c) => c.kind === "separate" && c.b)
      .map((c, i) => ({ c, a: resolve(c.a), b: resolve(c.b), color: FLAG_COLORS[i % FLAG_COLORS.length] }))
      .filter((x) => x.a && x.b);
  }

  // ---- floor plan -----------------------------------------------------------------------------
  function drawPlan() {
    const w = world();
    const v = w.venue;
    const W = v.width * S, H = v.height * S;
    const root = $("#plan");
    root.replaceChildren();
    root.setAttribute("viewBox", `-12 -12 ${W + 24} ${H + 24}`);

    const defs = svg("defs");
    defs.append(
      svg("radialGradient", { id: "g-warm" }, svg("stop", { offset: "0", "stop-color": "#f0a21a", "stop-opacity": ".62" }), svg("stop", { offset: ".55", "stop-color": "#f0a21a", "stop-opacity": ".22" }), svg("stop", { offset: "1", "stop-color": "#f0a21a", "stop-opacity": "0" })),
      svg("radialGradient", { id: "g-cold" }, svg("stop", { offset: "0", "stop-color": "#5b9be0", "stop-opacity": ".6" }), svg("stop", { offset: ".6", "stop-color": "#5b9be0", "stop-opacity": ".2" }), svg("stop", { offset: "1", "stop-color": "#5b9be0", "stop-opacity": "0" })),
      svg("clipPath", { id: "hall-clip" }, svg("rect", { x: 0, y: 0, width: W, height: H, rx: 6 })),
      svg("marker", { id: "arrowhead", viewBox: "0 0 10 10", refX: 8, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse" }, svg("path", { d: "M0 0 L10 5 L0 10 z", fill: "#237a69" })),
    );
    root.append(defs);
    root.append(svg("rect", { class: "wall", x: 0, y: 0, width: W, height: H, rx: 6 }));

    if ($("#heat").checked) {
      const heat = svg("g", { "clip-path": "url(#hall-clip)", "pointer-events": "none" });
      for (const o of v.openings) {
        const r = (o.kind === "door" ? 9.5 : 5.5) * S * Math.max(0.6, o.strength);
        heat.append(svg("circle", { cx: o.x * S, cy: o.y * S, r, fill: "url(#g-cold)" }));
      }
      for (const h of v.heaters) heat.append(svg("circle", { cx: h.x * S, cy: h.y * S, r: 8.5 * S, fill: "url(#g-warm)" }));
      root.append(heat);
    }

    if (v.aisle_y) root.append(svg("line", { class: "aisle", x1: 40, y1: v.aisle_y * S, x2: W - 90, y2: v.aisle_y * S }));
    if (v.stage) {
      const st = v.stage;
      root.append(svg("rect", { x: st.x * S, y: st.y * S, width: st.w * S - 3, height: st.h * S, rx: 4, fill: "#1b2048" }));
      const t = svg("text", { class: "fixture-label", x: (st.x + st.w / 2) * S - 2, y: (st.y + st.h / 2) * S, fill: "#fff", "text-anchor": "middle", transform: `rotate(-90 ${(st.x + st.w / 2) * S - 2} ${(st.y + st.h / 2) * S})` });
      t.style.fill = "#fff";
      t.textContent = "Stage";
      root.append(t);
    }
    for (const o of v.openings) {
      const x = o.x * S, y = o.y * S;
      const vertical = o.x === 0;
      if (o.kind === "door") root.append(svg("rect", { x: vertical ? -5 : x - 20, y: vertical ? y - 20 : y - 5, width: vertical ? 10 : 40, height: vertical ? 40 : 10, rx: 2, fill: "#5b9be0", stroke: "#1b2048", "stroke-width": 1.5 }, svg("title", {}, o.label)));
      else root.append(svg("rect", { x: x - 14, y: y - 3, width: 28, height: 6, rx: 2, fill: "#a8c8ee", stroke: "#1b2048", "stroke-width": 1 }, svg("title", {}, "Window")));
      if (o.kind === "door") {
        const lab = svg("text", { class: "fixture-label", x: vertical ? 10 : x, y: vertical ? y - 26 : y - 12, "text-anchor": vertical ? "start" : "middle" });
        lab.textContent = o.label;
        root.append(lab);
      }
    }

    const pm = partyMap();
    const pairs = separatePairs();
    // arrows for the last re-plan (drawn under tables so seats stay readable)
    const tm = tableMap();
    const arrows = svg("g", { "pointer-events": "none" });
    for (const a of state.arrows) {
      const f = tm[a.from], t = tm[a.to];
      if (!f || !t) continue;
      const x1 = f.x * S, y1 = f.y * S, x2 = t.x * S, y2 = t.y * S;
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2, dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1;
      const off = Math.min(40, len * 0.25);
      const cx = mx - (dy / len) * off, cy = my + (dx / len) * off;
      const sh = 40 / len; // stop short of the table centres
      const sx = x1 + dx * sh, sy = y1 + dy * sh, ex = x2 - dx * sh, ey = y2 - dy * sh;
      arrows.append(svg("path", { class: "arrow", d: `M${sx} ${sy} Q${cx} ${cy} ${ex} ${ey}`, "stroke-width": 1.5 + Math.min(a.size, 6) * 0.5, "marker-end": "url(#arrowhead)" }));
    }
    root.append(arrows);

    for (const t of v.tables) root.append(drawTable(t, pm, pairs));
    // heaters last so they stay visible between the tables
    for (const h of v.heaters) root.append(svg("g", { "pointer-events": "none" }, svg("circle", { cx: h.x * S, cy: h.y * S, r: 9, fill: "#fff", opacity: ".9" }), svg("circle", { cx: h.x * S, cy: h.y * S, r: 6, fill: "#d6452a" })));
  }

  function seatPositions(t) {
    const R = 1.78 * S, n = t.capacity;
    return Array.from({ length: n }, (_, i) => {
      const ang = -Math.PI / 2 + (i * 2 * Math.PI) / n;
      return { x: t.x * S + R * Math.cos(ang), y: t.y * S + R * Math.sin(ang), ang };
    });
  }

  function drawTable(t, pm, pairs) {
    const here = partiesAt(t.id);
    const g = svg("g", { class: "table" + (state.selected === t.id ? " selected" : ""), tabindex: 0, role: "button", "data-table": t.id });
    const used = unitsAt(t.id);
    g.setAttribute("aria-label", `Table ${t.id.slice(1)}, ${state.plan ? `${guestsAt(t.id)} guests` : "empty"}, ${comfortWord(t)}`);

    if (state.newIds.size && here.some((p) => state.newIds.has(p.id))) {
      g.append(svg("circle", { class: "halo-soft", cx: t.x * S, cy: t.y * S, r: 2.9 * S }), svg("circle", { class: "halo", cx: t.x * S, cy: t.y * S, r: 2.5 * S }));
    }
    if (state.arrows.some((a) => a.to === t.id)) g.append(svg("circle", { class: "dest", cx: t.x * S, cy: t.y * S, r: 2.55 * S }));

    const slots = seatPositions(t);
    let i = 0;
    const place = (cls, r, pos) => g.append(svg("circle", { class: cls, cx: pos.x, cy: pos.y, r }));
    for (const p of here) {
      for (const gu of p.guests) {
        if (gu.wheelchair && i + 1 < slots.length) {
          const a = slots[i], b = slots[i + 1];
          const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
          const deg = ((a.ang + b.ang) / 2) * (180 / Math.PI) + 90;
          g.append(svg("rect", { class: "seat-chair", x: -11, y: -5.5, width: 22, height: 11, rx: 5, transform: `translate(${mx} ${my}) rotate(${deg})` }));
          i += 2;
        } else if (i < slots.length) {
          const cls = gu.age_group === "elder" ? "seat-elder" : gu.age_group === "child" ? "seat-child" : "seat-adult";
          place(cls, gu.age_group === "child" ? 4.6 : 6.4, slots[i]);
          i += 1;
        }
      }
    }
    for (; i < slots.length; i++) place("seat-empty", 5, slots[i]);

    g.append(svg("circle", { class: "disc", cx: t.x * S, cy: t.y * S, r: 1.2 * S }));
    const id = svg("text", { class: "tid", x: t.x * S, y: t.y * S + 1 });
    id.textContent = t.id;
    g.append(id);
    if (state.plan) {
      const c = svg("text", { class: "tcount", x: t.x * S, y: t.y * S + 12 });
      c.textContent = `${used}/${t.capacity}`;
      g.append(c);
    }
    // flags for people who must be kept apart
    pairs.forEach((p, k) => {
      for (const side of [p.a, p.b]) {
        if (state.plan && state.plan[side.party] === t.id) {
          const fx = t.x * S + 22 + (pairs.length > 1 ? 0 : 0), fy = t.y * S - 22 + k * 14;
          g.append(svg("g", { class: "flag" }, svg("circle", { cx: fx, cy: fy, r: 7, fill: p.color, stroke: "#fff", "stroke-width": 1.5 }), (() => { const x = svg("text", { x: fx, y: fy }); x.textContent = "≠"; return x; })(), svg("title", {}, `Keep apart: ${p.a.name} and ${p.b.name}`)));
        }
      }
    });
    g.append(svg("title", {}, `Table ${t.id}`));
    return g;
  }

  function drawLegend() {
    const dot = (cls, r = 6) => `<svg viewBox="0 0 22 16" aria-hidden="true"><circle class="${cls}" cx="11" cy="8" r="${r}"/></svg>`;
    const chair = `<svg viewBox="0 0 22 16" aria-hidden="true"><rect class="seat-chair" x="1" y="2.5" width="20" height="11" rx="5"/></svg>`;
    const items = [
      [dot("seat-adult"), "Adult"], [dot("seat-child", 4.6), "Child"], [dot("seat-elder"), "Elder"], [chair, "Wheelchair user"],
    ];
    items.push([`<svg viewBox="0 0 22 16" aria-hidden="true"><circle cx="11" cy="8" r="6" fill="#d6452a"/></svg>`, "Heater"]);
    if (state.arrows.length) items.push([`<svg viewBox="0 0 22 16" aria-hidden="true"><path d="M2 12 Q11 0 20 8" fill="none" stroke="#237a69" stroke-width="2" marker-end="url(#arrowhead)"/></svg>`, "Moved"]);
    if (state.newIds.size) items.push([`<svg viewBox="0 0 22 16" aria-hidden="true"><circle cx="11" cy="8" r="6" fill="none" stroke="#f0a21a" stroke-width="3"/></svg>`, "New arrival"]);
    $("#legend").innerHTML = items.map(([svgHtml, label]) => `<li>${svgHtml}${label}</li>`).join("");
  }

  // ---- sidebar --------------------------------------------------------------------------------
  function render() {
    drawPlan();
    drawLegend();
    drawCounts();
    drawTableCard();
    drawPanel();
    for (const b of document.querySelectorAll(".tabs button")) b.setAttribute("aria-selected", String(b.dataset.tab === state.tab));
    $("#btn-plan").textContent = state.plan ? "Plan again from scratch" : "Plan seating";
    $("#btn-plan").disabled = state.busy || !state.problem;
    $("#btn-csv").disabled = state.busy || !state.plan;
  }

  function drawCounts() {
    const w = world();
    $("#counts").innerHTML = [
      [w.parties.reduce((n, p) => n + p.size, 0), "guests"],
      [w.parties.length, "households"],
      [w.venue.tables.length, "tables"],
    ].map(([n, label]) => `<div><dt>${label}</dt><dd>${n}</dd></div>`).join("");
  }

  function drawTableCard() {
    const box = $("#table-card");
    if (!state.selected) { box.hidden = true; return; }
    const t = tableMap()[state.selected];
    const here = partiesAt(t.id);
    box.hidden = false;
    box.innerHTML = `
      <div class="hh-head"><h2>Table ${esc(t.id.slice(1))}</h2><button class="small quiet" data-act="close-table" data-keep="1" type="button">Close</button></div>
      <p class="muted">${esc(comfortWord(t))}${t.accessible ? ", on the aisle" : ""}. ${state.plan ? `${unitsAt(t.id)} of ${t.capacity} seat units used.` : "Plan the seating to fill it."}</p>
      ${here.map((p) => `
        <div class="hh">
          <div class="hh-head"><strong>${esc(p.name)}</strong>${p.late ? ' <span class="tag">New arrival</span>' : ""}
            <button class="small" data-act="drop" data-party="${esc(p.id)}" type="button">Can't come</button></div>
          <ul class="guests">${p.guests.map((g) => `<li>${esc(g.name)}${g.wheelchair ? " (wheelchair)" : g.age_group === "child" ? " (child)" : ""}</li>`).join("")}</ul>
        </div>`).join("") || (state.plan ? '<p class="muted">Nobody is seated here.</p>' : "")}`;
  }

  function drawPanel() {
    const p = $("#panel");
    p.setAttribute("aria-labelledby", "tab-" + state.tab);
    p.innerHTML = { summary: summaryHtml, late: lateHtml, rules: rulesHtml }[state.tab]();
  }

  function summaryHtml() {
    if (!state.result) {
      return `<h2>Ready to plan</h2>
        <p>${state.problem ? `This wedding has ${state.problem.parties.reduce((n, x) => n + x.size, 0)} guests, a stage at one end, five heaters and a cold main door.` : "Loading the wedding."}</p>
        <p class="muted">Press <strong>Plan seating</strong>. The planner will keep elders and wheelchair users out of the draught, keep the feuding uncles apart, and give the warm tables to the people who feel the cold most.</p>`;
    }
    const r = state.result, m = r.verify.metrics;
    const tick = (ok, soft) => `<span class="tick${ok ? "" : soft ? " soft" : " warn"}" aria-hidden="true">${ok ? "✓" : "!"}</span>`;
    const row = (ok, text, soft) => `<li>${tick(ok, soft)}<span>${text}</span></li>`;
    const violations = r.verify.violations.length
      ? `<h3>Needs attention</h3><ul class="checks">${r.verify.violations.map((v) => row(false, esc(v.message))).join("")}</ul>` : "";
    const pairs = separatePairs().map((x) => {
      const pm = partyMap();
      const ta = state.plan[x.a.party], tb = state.plan[x.b.party];
      return `<li>${tick(ta !== tb)}<span>${esc(x.c.note || "Kept apart")}: ${esc(pm[x.a.party] ? x.a.name : x.a.name)} at ${esc(ta)}, ${esc(x.b.name)} at ${esc(tb)}.</span></li>`;
    }).join("");
    return `
      <h2>${r.mode === "resolve" ? "Updated plan" : "Seating plan"}</h2>
      <p>${esc(r.narrative)}</p>
      ${compareHtml(r)}
      <ul class="checks">
        ${row(m.draught_sensitive_ok === m.draught_sensitive_parties, `${m.draught_sensitive_ok} of ${m.draught_sensitive_parties} households with elders or wheelchair users are away from the draught.`)}
        ${row(m.wheelchair_ok === m.wheelchair_parties, `${m.wheelchair_ok} of ${m.wheelchair_parties} wheelchair households are on the aisle with a clear bay.`)}
        ${pairs}
        ${m.warm_requests ? row(m.warm_requests_ok === m.warm_requests, `${m.warm_requests_ok} of ${m.warm_requests} "somewhere warm" requests got a warm table.`, true) : ""}
        ${row(m.together_met === m.together_pairs, `${m.together_met} of ${m.together_pairs} families that asked to sit together are at the same table.`, true)}
        ${row(true, `Warmth score ${m.comfort_score} out of 100, weighted towards elders and children.`, true)}
      </ul>
      ${violations}
      <h3>How it was checked</h3>
      <p class="muted">Solved in ${r.solve.wall_time.toFixed(1)} seconds. A separate checker then re-read the plan against every rule: ${r.verify.ok ? "no violations." : `${r.verify.violations.length} problem${r.verify.violations.length === 1 ? "" : "s"} found.`}</p>
      ${movesHtml(r)}`;
  }

  function compareHtml(r) {
    if (!r.diff || !r.baseline) return "";
    const max = Math.max(r.diff.moved_guests, r.baseline.moved_guests, 1);
    const bar = (cls, n, label) => `<div class="bar-row"><span>${label}: <strong>${plural(n, "guest")}</strong> moved</span><div class="bar"><span class="${cls}" style="width:${Math.max(1, (n / max) * 100)}%"></span></div></div>`;
    return `<div class="compare" aria-label="Guests moved compared with a full re-plan">${bar("smart", r.diff.moved_guests, "This plan")}${bar("scratch", r.baseline.moved_guests, "Re-planning from scratch")}</div>`;
  }

  function movesHtml(r) {
    if (!r.diff) return "";
    const arrive = r.diff.newcomers.map((n) => `<li><span class="route">${esc(n.name)} to ${esc(n.table)}</span><br><span class="muted">${esc(n.table_description)}</span></li>`).join("");
    const moved = r.diff.moves.map((m) => `<li><span class="route">${esc(m.name)}: ${esc(m.from)} to ${esc(m.to)}</span><br><span class="muted">${plural(m.size, "guest")}. ${esc(m.reason)}</span></li>`).join("");
    return `<h3>What changed</h3><ul class="moves">${arrive}${moved || '<li><span class="muted">Nobody else moved.</span></li>'}</ul>`;
  }

  function lateHtml() {
    const f = state.lateForm;
    const total = f.adults + f.children + f.elders;
    return `
      <h2>A family just RSVPed</h2>
      <p class="muted">Add a household after the plan is made. Only the guests who have to move will move.</p>
      <div class="chips"><button class="chip" data-act="use-example" type="button">Use the Kapoor family example</button></div>
      <form id="late-form" autocomplete="off">
        <div class="field"><label for="lf-name">Household name</label><input type="text" id="lf-name" value="${esc(f.name)}" maxlength="80"></div>
        <div class="row3">
          ${["adults:Adults", "children:Children", "elders:Elders", "chairs:Wheelchairs"].map((s) => { const [k, l] = s.split(":"); return `<div class="field"><label for="lf-${k}">${l}</label><input type="number" id="lf-${k}" min="0" max="9" value="${f[k]}"></div>`; }).join("")}
        </div>
        <p class="muted">${plural(total, "guest")}. Wheelchair users need an aisle table and two seats' worth of room.</p>
        <button class="primary" type="submit" ${state.plan ? "" : "disabled"}>Add household and re-seat</button>
        ${state.plan ? "" : '<p class="muted">Plan the seating first.</p>'}
      </form>`;
  }

  function rulesHtml() {
    const w = state.problem;
    const cons = w ? w.constraints : [];
    const soft = cons.filter((c) => c.kind === "together" && !c.hard).length;
    const listed = cons.filter((c) => !(c.kind === "together" && !c.hard));
    const parse = state.parse;
    const ruleItem = (c) => `<li><span>${esc(c.note || c.kind)}${c.source === "nl" ? ' <span class="tag">Added by you</span>' : ""}</span>${c.source === "nl" ? `<button class="small quiet" data-act="remove-rule" data-id="${esc(c.id)}" type="button" aria-label="Remove rule">Remove</button>` : ""}</li>`;
    let parseHtml = "";
    if (parse) {
      const src = parse.source === "strands" ? '<span class="tag agent">Strands agent on Amazon Bedrock</span>' : '<span class="tag">Built-in parser</span>';
      parseHtml = `<h3>What the planner understood ${src}</h3>
        ${parse.message ? `<p>${esc(parse.message)}</p>` : ""}
        ${parse.unresolved.map((u) => `<p><strong>${esc(u.text)}</strong><br><span class="muted">${esc(u.reason)}${u.candidates && u.candidates.length ? ` Did you mean: ${u.candidates.map(esc).join(", ")}?` : ""}</span></p>`).join("")}
        ${parse.agent_error ? `<p class="muted">The agent was unavailable, so the built-in parser answered (${esc(parse.agent_error)}).</p>` : ""}`;
    }
    return `
      <h2>Tell the planner a rule</h2>
      <p class="muted">Write it the way you'd say it. Rules you add can be applied without re-seating everyone.</p>
      <form id="rule-form">
        <div class="field"><label for="rule-text">Rule</label><textarea id="rule-text" rows="3" maxlength="500" placeholder="Keep Mama ji and Fufa ji at separate tables"></textarea></div>
        <div class="chips">
          ${["Seat the Verma household with the Agarwal household", "Mahesh Verma needs somewhere warm", "Put Dinesh Agarwal at table 12"].map((t) => `<button class="chip" type="button" data-act="example-rule" data-text="${esc(t)}">${esc(t)}</button>`).join("")}
        </div>
        <button class="primary" type="submit" ${state.problem ? "" : "disabled"}>Add rule</button>
      </form>
      ${parseHtml}
      ${state.pendingRules ? `<div class="banner info" style="margin:12px 0 0">New rules are waiting. <button class="small primary" data-act="apply-rules" type="button" ${state.plan ? "" : "disabled"}>Apply with the fewest moves</button></div>` : ""}
      <h3>Rules in this plan</h3>
      <ul class="rule-list">${listed.map(ruleItem).join("") || '<li><span class="muted">No special rules yet.</span></li>'}</ul>
      ${soft ? `<p class="muted">Plus ${soft} family preferences to sit together, which the planner honours when it can.</p>` : ""}
      ${inferenceHtml()}`;
  }

  // What the rule engine inferred from the guest knowledge graph (shown after a plan exists).
  function inferenceHtml() {
    const inf = state.result && state.result.inference;
    if (!inf) return "";
    const view = state.view || state.problem;
    const derived = (view.constraints || []).filter((c) => c.source === "rule");
    const hard = derived.filter((c) => c.hard);
    const m = state.result.verify && state.result.verify.metrics;
    const fired = inf.rules.filter((r) => r.fired > 0);
    return `<h3>Inferred from the guest graph</h3>
      <p class="muted">${inf.inferred_relations} relations inferred, ${inf.derived_constraints} constraints derived.${m ? ` ${m.companion_ok} of ${m.companion_households} households know someone at their table; ${m.affinity_met} of ${m.affinity_pairs} related pairs share a table.` : ""}</p>
      <ul class="rule-list">${fired.map((r) => `<li><span><strong>${esc(r.id)}</strong> ${esc(r.name)} <span class="tag">${r.fired}</span><br><span class="muted">${esc(r.description)}</span></span></li>`).join("")}</ul>
      ${hard.length ? `<h3>Hard rules the graph added</h3><ul class="rule-list">${hard.map((c) => `<li><span>${esc(c.note)} <span class="tag">${esc(c.derived_from[0] || "rule")}</span></span></li>`).join("")}</ul>` : ""}
      ${inf.skipped.length ? `<p class="muted">${inf.skipped.map((x) => esc(x.message)).join("<br>")}</p>` : ""}`;
  }

  // ---- actions --------------------------------------------------------------------------------
  function adoptResult(result) {
    state.result = result;
    state.plan = result.assignments;
    state.view = result.problem;
  }

  async function plan() {
    showBanner([]);
    try {
      const result = await runJob("/api/solve", { problem: state.problem, time_limit: 12 });
      adoptResult(result);
      state.arrows = [];
      state.newIds = new Set();
      state.pendingRules = false;
      state.selected = null;
      state.tab = "summary";
    } catch (e) {
      showBanner(e.errors || [e.message]);
    }
    render();
  }

  async function resolve({ add = [], remove = [] }) {
    showBanner([]);
    const prevWorld = state.problem;
    try {
      const result = await runJob("/api/resolve", {
        problem: state.problem,
        previous: state.plan,
        add_parties: add,
        remove_party_ids: remove,
        move_penalty: MOVE_PENALTY,
        time_limit: 10,
      });
      const removed = new Set(remove);
      state.problem = { ...prevWorld, parties: prevWorld.parties.filter((p) => !removed.has(p.id)).concat(add.map((p) => ({ ...p, late: true }))) };
      adoptResult(result);
      state.arrows = result.diff ? result.diff.moves.map((m) => ({ from: m.from, to: m.to, size: m.size })) : [];
      state.newIds = new Set(result.new_party_ids || []);
      state.pendingRules = false;
      state.selected = null;
      state.tab = "summary";
    } catch (e) {
      showBanner(e.errors || [e.message]);
    }
    render();
  }

  function buildLateParty(f) {
    state.lateSeq += 1;
    const seq = state.lateSeq;
    const surname = (f.name.trim().split(/\s+/)[0] || "Guest");
    const guests = [];
    let chairs = f.chairs;
    const make = (age, count, label) => {
      for (let i = 1; i <= count; i++) {
        const wheelchair = age !== "child" && chairs > 0 ? (chairs--, true) : false;
        guests.push({ id: `gl${seq}-${guests.length + 1}`, name: `${surname} ${label} ${i}`, age_group: age, wheelchair, note: "" });
      }
    };
    make("elder", f.elders, "elder");
    make("adult", f.adults, "adult");
    make("child", f.children, "child");
    // Any wheelchair users left over (more chairs than adults/elders) are ignored.
    return { id: `p-late-${seq}-${Date.now() % 10000}`, name: f.name.trim() || "Late household", family: surname, guests, late: true, pinned_table: null, cold_sensitive: false, warm_boost: 1 };
  }

  async function addRule(text) {
    showBanner([]);
    setBusy(true, "Reading your rule");
    try {
      const parse = await api("/api/parse", { method: "POST", body: { text, problem: state.problem } });
      state.parse = parse;
      if (parse.constraints.length) {
        state.problem = { ...state.problem, constraints: state.problem.constraints.concat(parse.constraints) };
        state.pendingRules = true;
      }
    } catch (e) {
      showBanner([e.message]);
    } finally {
      setBusy(false);
    }
    render();
  }

  function downloadCsv() {
    const tm = tableMap();
    const rows = [["Table", "Household", "Guest", "Age group", "Wheelchair", "Table comfort (0-100)"]];
    for (const p of world().parties) {
      const tid = state.plan[p.id];
      for (const g of p.guests) rows.push([tid, p.name, g.name, g.age_group, g.wheelchair ? "yes" : "", Math.round((tm[tid]?.comfort ?? 0) * 100)]);
    }
    rows.sort((a, b) => (a[0] > b[0] ? 1 : a[0] < b[0] ? -1 : 0) || String(a[1]).localeCompare(String(b[1])));
    const head = rows.shift();
    rows.unshift(head);
    const csv = rows.map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(",")).join("\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
    a.download = "seating-plan.csv";
    a.click();
    URL.revokeObjectURL(a.href);
  }

  // ---- events ---------------------------------------------------------------------------------
  function showTip(e, t) {
    const tip = $("#tip");
    const here = partiesAt(t.id);
    const names = here.slice(0, 3).map((p) => esc(p.name)).join("<br>");
    tip.innerHTML = `<strong>Table ${esc(t.id.slice(1))}</strong><br>${esc(comfortWord(t))}${t.accessible ? ", on the aisle" : ""}${state.plan ? `<br>${plural(guestsAt(t.id), "guest")} in ${plural(here.length, "household")}<br>${names}${here.length > 3 ? `<br>and ${here.length - 3} more` : ""}` : ""}`;
    tip.hidden = false;
    const r = tip.getBoundingClientRect();
    const x = Math.min(window.innerWidth - r.width - 8, (e.clientX ?? 0) + 14);
    const y = Math.min(window.innerHeight - r.height - 8, (e.clientY ?? 0) + 14);
    tip.style.left = Math.max(8, x) + "px";
    tip.style.top = Math.max(8, y) + "px";
  }

  function bind() {
    const planEl = $("#plan");
    planEl.addEventListener("click", (e) => {
      const g = e.target.closest(".table");
      if (!g) return;
      state.selected = state.selected === g.dataset.table ? null : g.dataset.table;
      render();
    });
    planEl.addEventListener("keydown", (e) => {
      const g = e.target.closest && e.target.closest(".table");
      if (g && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); state.selected = g.dataset.table; render(); $("#table-card").scrollIntoView({ block: "nearest" }); }
    });
    planEl.addEventListener("mousemove", (e) => {
      const g = e.target.closest(".table");
      if (!g) { $("#tip").hidden = true; return; }
      showTip(e, tableMap()[g.dataset.table]);
    });
    planEl.addEventListener("mouseleave", () => ($("#tip").hidden = true));
    planEl.addEventListener("focusin", (e) => {
      const g = e.target.closest && e.target.closest(".table");
      if (g) { const r = g.getBoundingClientRect(); showTip({ clientX: r.right, clientY: r.top }, tableMap()[g.dataset.table]); }
    });
    planEl.addEventListener("focusout", () => ($("#tip").hidden = true));

    $("#heat").addEventListener("change", drawPlan);
    $("#btn-plan").addEventListener("click", plan);
    $("#btn-csv").addEventListener("click", downloadCsv);

    document.querySelector(".tabs").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-tab]");
      if (!b) return;
      state.tab = b.dataset.tab;
      render();
    });

    document.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-act]");
      if (!b || state.busy && !b.dataset.keep) return;
      const act = b.dataset.act;
      if (act === "close-table") { state.selected = null; render(); }
      else if (act === "drop") { await resolve({ remove: [b.dataset.party] }); }
      else if (act === "use-example") { Object.assign(state.lateForm, { name: "Kapoor household (late RSVP)", adults: 2, children: 2, elders: 2, chairs: 1 }); render(); }
      else if (act === "example-rule") { const ta = $("#rule-text"); ta.value = b.dataset.text; ta.focus(); }
      else if (act === "remove-rule") { state.problem = { ...state.problem, constraints: state.problem.constraints.filter((c) => c.id !== b.dataset.id) }; state.pendingRules = true; drawPanel(); }
      else if (act === "apply-rules") { await resolve({}); }
    });

    document.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.busy) return;
      if (e.target.id === "late-form") {
        const num = (id) => Math.max(0, Math.min(9, parseInt($(id).value, 10) || 0));
        state.lateForm = { name: $("#lf-name").value, adults: num("#lf-adults"), children: num("#lf-children"), elders: num("#lf-elders"), chairs: num("#lf-chairs") };
        const f = state.lateForm;
        if (f.adults + f.children + f.elders === 0) { showBanner(["Add at least one guest to the household."]); return; }
        await resolve({ add: [buildLateParty(f)] });
      } else if (e.target.id === "rule-form") {
        const text = $("#rule-text").value.trim();
        if (text) await addRule(text);
      }
    });
  }

  // ---- start ----------------------------------------------------------------------------------
  async function init() {
    bind();
    state.view = null;
    drawLegend();
    $("#panel").innerHTML = '<p class="muted">Loading the wedding.</p>';
    try {
      const demo = await api("/api/demo");
      state.problem = demo.problem;
      state.lateExample = demo.late_party;
      $("#btn-plan").disabled = false;
    } catch (e) {
      showBanner([e.message]);
    }
    if (state.problem) render();
  }
  init();
})();
