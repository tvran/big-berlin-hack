// Main page (index.html): goal prompt -> path map -> workspace pane (design handoff "3a").
// Uses the shared helpers in app.js ($, el, api, state, renderModes, token + PDF helpers).

const SAVE_KEY = "bureaucat:case";
const DRAFT_KEY = "bureaucat:draft";
const TERMS_KEY = "bureaucat:terms";
const APPOINTMENT_URL = "https://service.berlin.de/terminvereinbarung/";

function hasAgreedToTerms() {
  try {
    return localStorage.getItem(TERMS_KEY) === "true" ||
      localStorage.getItem("bc-agreed") === "1" ||
      localStorage.getItem("bureaucat:agreed") === "true";
  } catch (e) {
    return false;
  }
}

function setAgreedToTerms(value) {
  try {
    if (value) {
      localStorage.setItem(TERMS_KEY, "true");
      localStorage.setItem("bc-agreed", "1");
      localStorage.setItem("bureaucat:agreed", "true");
    } else {
      localStorage.removeItem(TERMS_KEY);
      localStorage.removeItem("bc-agreed");
      localStorage.removeItem("bureaucat:agreed");
    }
  } catch (e) {
    // catch exceptions silently
  }
}

const TYPE_LABEL = { step: "STEP", document: "DOCUMENT", form: "FORM", secure: "SECURE", appointment: "APPOINTMENT", goal: "GOAL" };
const RADIUS = { step: 32, document: 30, form: 34, secure: 30, appointment: 38, goal: 46 };

const SERVICES = {
  anmeldung: (s) => ({
    goal: `Register in ${s.to_city || "Germany"}`, title: `Your path to registering in ${s.to_city || "Germany"}`,
    procedure: "Anmeldung — residence registration", end: ["Meldebescheinigung", "You're registered"],
    outcome: "You'll get your registration certificate (Meldebescheinigung) at the counter, the same day.",
  }),
  kindergeld: () => ({
    goal: "Kindergeld", title: "Your path to Kindergeld", procedure: "Kindergeld — child benefit",
    end: ["Kindergeld", "Application sent"], outcome: "Send the signed application to the Familienkasse yourself. They reply by post.",
  }),
  wohngeld: () => ({
    goal: "Wohngeld", title: "Your path to Wohngeld", procedure: "Wohngeld — housing benefit",
    end: ["Wohngeld", "Application sent"], outcome: "Send the signed application to your Wohngeld office yourself. They reply by post.",
  }),
};
const service = (s) => (SERVICES[s.service] || (() => ({
  goal: s.topic || "Your goal", title: "Your path", procedure: s.topic || s.service,
  end: ["Goal reached", "All steps done"], outcome: "You've worked through every step.",
})))(s);

// The API returns a checklist, not typed steps: derive type and order here (no contract change).
// Layers = columns of the map; nodes in one layer can be done in parallel.
function buildSteps(r) {
  const s = r.situation || {};
  const svc = service(s);
  const hasForm = Boolean(r.form_id && r.form_id !== "not-supported");
  const typeOf = (i) => {
    const t = `${i.id} ${i.title}`;
    if (/appoint|termin|book/i.test(t)) return "appointment";
    if (/landlord|wohnungsgeber|passport|\bid\b|document|bring|unterlagen|certificate|bescheinigung/i.test(t)) return "document";
    return "step";
  };
  const route = s.from_city && s.to_city ? `${s.from_city} → ${s.to_city}` : (s.to_city || svc.goal);
  const layers = [[{ id: "goal", type: "step", title: "Your goal", sub: route }]];
  const own = hasForm ? [
    { id: "form", type: "form", title: "Fill the form", sub: "we pre-fill what you told us" },
    { id: "secure", type: "secure", title: "Secure fields", sub: "SMS code" },
    { id: "review", type: "step", title: "Review & sign", sub: "Print, sign by hand" },
  ] : [];
  let placed = !hasForm;
  const seen = new Set();
  const placeOwn = () => { own.forEach((n) => layers.push([n])); placed = true; };
  for (const item of r.checklist || []) {
    if (hasForm && s.service === "anmeldung" && item.id === "register") continue; // the form step is the registration
    const type = typeOf(item);
    if (!placed && type === "appointment") placeOwn(); // fill in and sign before the appointment
    let id = `c-${item.id}`;
    while (seen.has(id)) id += "_"; // edges and positions are keyed by id
    seen.add(id);
    const node = { id, type, title: item.title, sub: item.due_label, item };
    const last = layers[layers.length - 1];
    if (type === "document" && last[0].type === "document" && last[0].item) last.push(node);
    else layers.push([node]);
  }
  if (!placed) placeOwn();
  layers.push([{ id: "end", type: "goal", title: svc.end[0], sub: svc.end[1] }]);

  const L = layers.length;
  const steps = [];
  layers.forEach((layer, li) => layer.forEach((n, j) => {
    const k = layer.length, off = j - (k - 1) / 2;
    const zig = k === 1 && li > 0 && li < L - 1 ? (li % 2 ? -0.07 : 0.06) : 0; // gentle zig-zag: near-straight edges clear the labels
    steps.push({ ...n, r: RADIUS[n.type], t: li / (L - 1), wy: 0.5 + zig + off * Math.min(0.4, 0.8 / k),
      // narrow strip: single steps criss-cross left/right so a straight path stays spread out
      nx: k === 1 && li > 0 && li < L - 1 ? (li % 2 ? 0.28 : 0.72) : 0.5 + off * Math.min(0.46, 0.9 / k), deps: li ? layers[li - 1].map((p) => p.id) : [] });
  }));
  return steps;
}

if (typeof module !== "undefined") module.exports = { buildSteps, hasAgreedToTerms, setAgreedToTerms }; // for tests/test_path_steps.py

if (typeof document !== "undefined" && $("stage")) {
  if (new URLSearchParams(window.location.search).has("reset_terms")) {
    setAgreedToTerms(false);
  }

  const RM = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const anim = (node, frames, opts) => (RM || !node?.animate ? null : node.animate(frames, opts));
  const P = { phase: "intro", goal: "", r: null, steps: [], cur: 1, active: 0, open: false, o: 0, raf: 0, preview: null };
  const isPhone = () => innerWidth < 760;
  const paneFrac = () => (isPhone() ? 1 : 0.64);
  const fmtDate = (iso) => new Date(`${iso.slice(0, 10)}T12:00:00`).toLocaleDateString("en-GB", { day: "numeric", month: "short" });

  const save = () => {
    try {
      sessionStorage.setItem(SAVE_KEY, JSON.stringify({ goal: P.goal, r: P.r, cur: P.cur, formValues: state.formValues,
        total: P.steps.length }));
    } catch (_) { /* private mode: the case still lives on the server */ } // per tab: no personal data left on shared laptops
  };
  const restart = (draft = "") => {
    try { sessionStorage.removeItem(SAVE_KEY); sessionStorage.setItem(DRAFT_KEY, draft); } catch (_) { /* ignore */ }
    if (state.caseId) clearCaseToken(state.caseId);
    state.caseId = null; state.token = null; state.formValues = null; // full reset is the reload below
    location.assign(location.pathname);
  };

  // ---------- Stage 1: goal prompt ----------
  const msg = $("message");
  const syncAsk = () => { $("ask-btn").disabled = !msg.value.trim(); };
  msg.addEventListener("input", syncAsk);
  msg.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (msg.value.trim()) $("ask-form").requestSubmit(); }
  });
  $("ask-form").addEventListener("submit", (e) => { e.preventDefault(); if (msg.value.trim()) ask(msg.value.trim()); });
  const clarification = $("clarify-form");
  const cityInput = $("clarify-city");
  clarification.addEventListener("submit", (e) => {
    e.preventDefault();
    if (cityInput.value.trim()) ask(P.goal, cityInput.value.trim());
  });
  $("clarify-edit").addEventListener("click", () => {
    clarification.classList.add("hidden");
    cityInput.value = "";
    $("ask-form").classList.remove("hidden");
    msg.focus();
  });
  $("start-over-btn").addEventListener("click", () => restart());
  $("edit-goal").addEventListener("click", () => restart(P.goal));

  const agreeStep = $("step-agree");
  if (agreeStep) {
    const cb = agreeStep.querySelector("input[type=\"checkbox\"]");
    const btn = agreeStep.querySelector("#agree-continue-btn") || agreeStep.querySelector("button");
    if (cb && btn) {
      cb.addEventListener("change", (e) => { btn.disabled = !e.target.checked; });
      btn.addEventListener("click", () => {
        setAgreedToTerms(true);
        agreeStep.classList.add("hidden");
        showGraph(true);
      });
    }
  }

  const showNote = (text, isError) => {
    const n = $("ask-note");
    n.hidden = !text; n.textContent = text || ""; n.classList.toggle("bc-error", Boolean(isError));
  };

  async function ask(goal, destinationCity = null) {
    if (P.phase !== "intro") return; // double click / Enter+click would create two cases
    P.phase = "loading"; $("ask-btn").disabled = true;
    P.goal = goal; showNote("");
    const intro = $("intro");
    await anim($("step-ask"), [{ opacity: 1, transform: "none" }, { opacity: 0, transform: "translateY(-28px)" }],
      { duration: 420, easing: "cubic-bezier(.4,0,.2,1)", fill: "forwards" })?.finished;
    intro.classList.add("hidden");
    const think = $("step-loading");
    $("thinking-goal").textContent = `“${goal}”`; $("live-step").textContent = "";
    think.classList.remove("hidden");
    anim(think, [{ opacity: 0, transform: "translateY(16px)" }, { opacity: 1, transform: "none" }], { duration: 420, easing: "ease-out" });
    const bar = $("thinking-bar"); bar.style.transition = "none"; bar.style.width = "0";
    requestAnimationFrame(() => { bar.style.transition = "width 12s cubic-bezier(.1,.6,.3,1)"; bar.style.width = "88%"; });
    try {
      const [r] = await Promise.all([askStreaming({ message: goal, clarify: true, destination_city: destinationCity, language: window.bcLang ? window.bcLang() : null }), new Promise((ok) => setTimeout(ok, RM ? 0 : 900))]);
      if (r.clarification === "destination_city") {
        think.classList.add("hidden");
        backToIntro(goal);
        $("ask-form").classList.add("hidden");
        clarification.classList.remove("hidden");
        showNote(`“${goal}”`);
        cityInput.focus();
        return;
      }
      if (!r.checklist?.length) { // out of scope: the answer is all there is
        think.classList.add("hidden"); backToIntro(goal); showNote(r.answer); return;
      }
      await loadCase(r);
      bar.style.transition = "width .25s ease-out"; bar.style.width = "100%";
      await new Promise((ok) => setTimeout(ok, RM ? 0 : 280));
      think.classList.add("hidden");
      save();
      const agreeStep = $("step-agree");
      if (agreeStep && !hasAgreedToTerms()) {
        P.phase = "agree";
        agreeStep.classList.remove("hidden");
      } else {
        showGraph(true);
      }
    } catch (e) {
      think.classList.add("hidden"); backToIntro(goal); showNote(e.message, true);
    }
  }
  function backToIntro(goal) {
    P.phase = "intro";
    $("intro").classList.remove("hidden");
    $("step-ask").getAnimations?.().forEach((a) => a.cancel());
    msg.value = goal; syncAsk();
  }

  // Streams the agent's progress into the loading view, then returns the final result.
  async function askStreaming(body) {
    let res;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 90000); // like api(): the loading view must never hang
    try {
      res = await fetch("/api/ask/stream", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: ctrl.signal });
    } catch (_) { res = null; }
    try { return await readStream(res, body); } catch (e) {
      throw ctrl.signal.aborted ? new Error("The answer took too long. Please try again.") : e;
    } finally { clearTimeout(timer); }
  }
  async function readStream(res, body) {
    if (res && (res.status === 429 || res.status === 413)) throw new Error(await friendlyError(res));
    if (!res || !res.ok || !res.body) return api("/api/ask", { method: "POST", body: JSON.stringify(body) });
    const reader = res.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const line = buf.slice(0, i).replace(/^data: /, ""); buf = buf.slice(i + 2);
        if (!line.trim()) continue;
        const ev = JSON.parse(line);
        if (ev.type === "step") $("live-step").textContent = ev.text;
        else if (ev.type === "result") return ev.data;
        else if (ev.type === "error") throw new Error(`${ev.status}: ${ev.detail}`);
      }
    }
    throw new Error("The connection closed before the answer arrived. Please try again.");
  }

  async function loadCase(r, saved = {}) {
    P.r = r; state.caseId = r.case_id; state.formId = r.form_id;
    state.token = loadCaseToken(r.case_id);
    renderModes(r.mode);
    // Carry what the user already told us into the form so they don't type it twice.
    const sit = r.situation || {};
    state.formValues = saved.formValues || {};
    [["move_in_date", sit.move_in_date], ["new_city", sit.to_city], ["prev_city", sit.from_city]]
      .forEach(([k, v]) => { if (v && !state.formValues[k]) state.formValues[k] = v; });
    state.schema = r.form_id && r.form_id !== "not-supported" ? await api(`/api/forms/${r.form_id}`) : null;
    P.steps = buildSteps(r);
    const form = P.steps.find((n) => n.id === "form");
    if (form && state.schema) form.sub = `${editableFields().length} fields · we pre-fill`;
    P.cur = Math.min(saved.cur ?? 1, P.steps.length);
  }

  // ---------- Stage 2: path map ----------
  const graph = $("graph"), stage = $("stage"), pane = $("pane"), svg = $("edges");
  const NS = "http://www.w3.org/2000/svg";

  function showGraph(animateIn) {
    P.phase = "graph";
    const sit = P.r.situation || {}, svc = service(sit);
    const due = (P.r.checklist || []).map((i) => i.due).filter(Boolean).sort()[0];
    $("map-title").textContent = svc.title;
    $("map-meta").textContent = [`${P.steps.length} steps`, due && `first deadline ${fmtDate(due)}`].filter(Boolean).join(" · ");
    $("goal-pill").textContent = `Goal · ${svc.goal}`;
    P.dueText = due ? ` · due ${fmtDate(due)}` : "";
    $("goalbar").classList.remove("hidden");
    const link = `case.html?id=${encodeURIComponent(state.caseId)}`; // same tab: the unlock token is per-tab
    $("my-case-link").href = link; $("my-case-link").classList.remove("hidden");
    $("case-page-link").href = link;

    $("nodes").replaceChildren(...P.steps.map((n, i) => {
      const b = el("button", { type: "button", class: `bc-node t-${n.type}`, "data-id": n.id, title: n.title });
      const inner = el("span", { class: "bc-node-in" });
      const wrap = el("span", { class: "bc-shape-wrap" });
      const shape = el("span", { class: "bc-shape" });
      shape.append(el("span", { class: "bc-glyph" }));
      wrap.append(shape);
      const label = el("span", { class: "bc-nlabel" });
      label.style.top = `${n.r + 12}px`;
      label.append(el("span", { class: "bc-title" }, n.title), el("span", { class: "bc-sub" }, n.sub || ""));
      inner.append(wrap, label); b.append(inner);
      b.addEventListener("click", () => openStep(i));
      n.el = b;
      return b;
    }));
    svg.querySelectorAll("path[data-a]").forEach((p) => p.remove());
    P.steps.forEach((n) => n.deps.forEach((a) => {
      const p = document.createElementNS(NS, "path");
      p.dataset.a = a; p.dataset.b = n.id;
      svg.append(p);
    }));
    graph.classList.remove("hidden");
    paint(); layout(P.o);
    if (animateIn) enter();
  }

  const status = (i) => (i < P.cur ? "done" : i === P.cur ? "cur" : "up");
  const idx = (id) => P.steps.findIndex((n) => n.id === id);

  function paint() {
    P.steps.forEach((n, i) => {
      const b = n.el;
      const st = status(i);
      b.classList.remove("done", "cur", "up"); b.classList.add(st);
      b.querySelector(".bc-glyph").textContent = st === "done" ? "✓" : n.type === "goal" ? "GOAL" : String(i);
      b.setAttribute("aria-label", `${n.title}. Step ${i}, ${st === "done" ? "done" : st === "cur" ? "current step" : "upcoming"}. Open.`);
    });
    svg.querySelectorAll("path[data-a]").forEach((p) => {
      const done = idx(p.dataset.a) < P.cur;
      p.setAttribute("class", done ? "done" : "");
      p.setAttribute("marker-end", `url(#bc-${done ? "ink" : "mut"})`);
    });
    const n = Math.min(P.cur, P.steps.length);
    $("progress-text").textContent = `${n} of ${P.steps.length} done${P.dueText || ""}`;
    $("continue-label").textContent = P.cur < P.steps.length ? `Continue · ${P.steps[P.cur].title}` : "Review your case";
  }

  function layout(o) {
    const W = stage.offsetWidth, pf = paneFrac(), phone = isPhone();
    const L = new Set(P.steps.map((n) => n.t)).size;
    // Phones: a vertical list that scrolls (150px per row) instead of squeezing every step on one screen.
    const H = phone ? Math.max(stage.clientHeight, 150 + (L - 1) * 174 + 164) : stage.offsetHeight;
    graph.style.height = phone ? `${H}px` : "";
    const gw = W * (1 - o * pf), s = 1 - o * 0.24, mix = (a, b) => a + (b - a) * o;
    const [y0, y1] = phone ? [150 / H, 1 - 164 / H] : [0.15, 0.83];
    graph.style.width = `${gw}px`;
    pane.style.width = `${pf * 100}%`;
    pane.style.transform = `translateX(${(1 - o) * 102}%)`;
    pane.style.visibility = o > 0 ? "visible" : "hidden"; // no shadow peeking in while closed
    const pos = {};
    P.steps.forEach((n) => {
      const nx = n.nx, ny = y0 + (y1 - y0) * n.t;
      const wx = phone ? nx : 0.08 + 0.84 * n.t, wy = phone ? ny : n.wy; // phones only use the vertical layout
      const inset = Math.min(gw / 2, phone ? 78 : 82);
      pos[n.id] = { x: Math.min(gw - inset, Math.max(inset, mix(wx, nx) * gw)), y: mix(wy, ny) * H, r: n.r * s };
    });
    P.steps.forEach((n) => { const p = pos[n.id]; n.el.style.transform = `translate(${p.x}px,${p.y}px) scale(${s})`; });
    graph.querySelectorAll(".bc-sub").forEach((e) => { e.style.opacity = Math.max(0, 1 - o * 2); });
    graph.querySelectorAll("[data-fade]").forEach((e) => {
      e.style.opacity = Math.max(0, 1 - o * 2.5); e.style.pointerEvents = o > 0.1 ? "none" : "";
    });
    svg.querySelectorAll("path[data-a]").forEach((p) => {
      const A = pos[p.dataset.a], B = pos[p.dataset.b], ra = A.r + 6, rb = B.r + 8;
      const vertical = phone ? 1 : o; // edge direction follows the layout
      const m = (a, b) => [a[0] + (b[0] - a[0]) * vertical, a[1] + (b[1] - a[1]) * vertical];
      const wS = [A.x + ra, A.y], wE = [B.x - rb, B.y], nE = [B.x, B.y - rb];
      // Narrow: same column -> leave below the label; otherwise leave from the side facing the target, enter its top.
      const side = Math.abs(B.x - A.x) < A.r * 2 ? 0 : Math.sign(B.x - A.x);
      const nS = side ? [A.x + side * ra, A.y] : [A.x, A.y + ra + (phone ? 78 : 24) * s];
      const S = m(wS, nS), E = m(wE, nE);
      // Near-straight line with a slight upward bow (away from the labels under the shapes); straight when vertical.
      const dx = E[0] - S[0], dy = E[1] - S[1], len = Math.hypot(dx, dy) || 1;
      const up = dx >= 0 ? 1 : -1, k = 0.1 * Math.abs(dx);
      const C = [(S[0] + E[0]) / 2 + (up * dy / len) * k, (S[1] + E[1]) / 2 - (up * dx / len) * k];
      p.setAttribute("d", `M${S[0]},${S[1]} Q${C[0]},${C[1]} ${E[0]},${E[1]}`);
    });
    const place = (node, id, pad, op) => {
      const p = id && pos[id];
      if (!p) { node.style.opacity = 0; return; }
      const d = (p.r + pad) * 2;
      node.style.width = node.style.height = `${d}px`;
      node.style.transform = `translate(${p.x - d / 2}px,${p.y - d / 2}px)`;
      node.style.opacity = op;
    };
    place($("halo"), P.steps[P.cur]?.id, 0, 1);
    place($("ring"), P.steps[P.active]?.id, 8, o);
  }

  function enter() {
    const ease = "cubic-bezier(.3,1.35,.5,1)";
    graph.querySelectorAll(".bc-node-in").forEach((e, i) => anim(e, [{ opacity: 0, transform: "scale(.4)" }, { opacity: 1, transform: "scale(1)" }],
      { duration: 560, delay: 140 + i * 120, easing: ease, fill: "backwards" }));
    svg.querySelectorAll("path[data-a]").forEach((p) => {
      p.setAttribute("pathLength", "1"); p.style.strokeDasharray = "1";
      const a = anim(p, [{ strokeDashoffset: 1, opacity: 0 }, { strokeDashoffset: 0, opacity: 1 }],
        { duration: 520, delay: 260 + idx(p.dataset.a) * 120, easing: "ease-out", fill: "backwards" });
      const restore = () => { p.removeAttribute("pathLength"); p.style.strokeDasharray = ""; };
      if (a) a.onfinish = restore; else restore();
    });
    graph.querySelectorAll("[data-fade]").forEach((e, i) => anim(e, [{ opacity: 0, translate: "0 12px" }, { opacity: 1, translate: "0 0" }],
      { duration: 500, delay: i === 0 ? 0 : 1200, easing: "ease-out", fill: "backwards" }));
    anim($("halo"), [{ opacity: 0 }, { opacity: 1 }], { duration: 400, delay: 1300, fill: "backwards" });
  }

  function tween(target) {
    cancelAnimationFrame(P.raf);
    const from = P.o, t0 = performance.now(), D = RM ? 1 : 780;
    const e = (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
    const step = (now) => {
      const k = Math.min(1, (now - t0) / D);
      P.o = from + (target - from) * e(k); layout(P.o);
      if (k < 1) P.raf = requestAnimationFrame(step);
    };
    P.raf = requestAnimationFrame(step);
  }

  addEventListener("resize", () => { if (P.phase === "graph") layout(P.o); });
  $("continue-btn").addEventListener("click", () => openStep(Math.min(P.cur, P.steps.length - 1)));
  $("pane-close").addEventListener("click", closePane);
  $("pane-back").addEventListener("click", closePane);
  $("pane-chat-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("pane-chat-input"), button = $("pane-chat-btn"), history = $("pane-chat-history");
    const message = input.value.trim();
    if (!message || !state.caseId || button.disabled) return;
    button.disabled = true;
    $("pane-chat-widget").classList.add("expanded");
    const reply = el("div", { class: "bc-chat-msg ai" }, "Looking up your answer…");
    history.append(el("div", { class: "bc-chat-msg user" }, message), reply);
    history.scrollTop = history.scrollHeight;
    try {
      const result = await api(`/api/cases/${encodeURIComponent(state.caseId)}/followup`, {
        method: "POST", body: JSON.stringify({ message }),
      });
      reply.textContent = result.answer;
      if (input.value.trim() === message) input.value = "";
    } catch (error) {
      reply.textContent = error.message;
    } finally {
      button.disabled = false;
      history.scrollTop = history.scrollHeight;
    }
  });
  addEventListener("keydown", (e) => { if (e.key === "Escape" && P.open) closePane(); });

  // ---------- Workspace pane ----------
  function openStep(i) {
    const switching = P.open && P.active !== i;
    P.active = i;
    renderPane();
    if (switching) anim($("pane-body"), [{ opacity: 0, transform: "translateX(18px)" }, { opacity: 1, transform: "none" }], { duration: 300, easing: "cubic-bezier(.2,.8,.2,1)" });
    if (!P.open) { P.opener = document.activeElement; P.open = true; pane.inert = false; graph.inert = isPhone(); stage.classList.add("is-open"); stage.scrollTop = 0; tween(1); $("pane-close").focus({ preventScroll: true }); }
    layout(P.o);
  }
  function closePane() {
    if (!P.open) return;
    P.open = false; pane.inert = true; graph.inert = false; stage.classList.remove("is-open"); tween(0);
    if (pane.contains(document.activeElement) || document.activeElement === document.body) P.opener?.focus?.({ preventScroll: true });
  }

  // 401: a phone is bound to the case but this tab has no token. 404: the case is gone on the server.
  function caseError(e) {
    const body = $("pane-body");
    const fix = (text, label, fn) => {
      showError(text, body);
      const b = el("button", { type: "button", class: "bc-link" }, label);
      b.addEventListener("click", fn);
      body.querySelector(".error-box").append(" ", b);
    };
    if (/^Error 401/.test(e.message) && idx("secure") >= 0) fix("Unlock this case with the SMS code first.", "Go to Secure fields", () => openStep(idx("secure")));
    else if (/^Error 404/.test(e.message)) fix("This case has expired.", "Start over", () => restart(P.goal));
    else showError(e.message, body);
  }

  function renderPane() {
    const i = P.active, n = P.steps[i], st = status(i), last = P.steps.length - 1;
    $("pane-tag").textContent = `STEP ${String(i).padStart(2, "0")} · ${TYPE_LABEL[n.type]}`;
    const chip = $("pane-status");
    chip.className = `bc-chip s-${st}`;
    chip.textContent = st === "done" ? "Done" : st === "cur" ? "Current step" : "Upcoming";
    $("pane-title").textContent = n.title;
    clearError($("pane-body"));
    const which = n.item ? "item" : n.id;
    document.querySelectorAll("[data-pane]").forEach((p) => { p.hidden = p.dataset.pane !== which; });
    ({ goal: fillGoal, item: () => fillItem(n), form: fillForm, secure: fillSecure, review: fillReview, end: fillEnd })[which]();
    $("pane-body").scrollTop = 0;

    const btn = $("pane-primary");
    if (st === "done") btn.textContent = i < last ? `Next: ${P.steps[i + 1].title} →` : "Back to map";
    else if (st === "cur") btn.textContent = i === last ? "Finish" : `Mark done · Next: ${P.steps[i + 1].title}`;
    else btn.textContent = `Go to current: ${P.steps[P.cur].title}`;
  }

  $("pane-primary").addEventListener("click", async () => {
    const i = P.active, st = status(i), last = P.steps.length - 1, btn = $("pane-primary");
    if (st === "up") return openStep(P.cur);
    if (st === "done") return i < last ? openStep(i + 1) : closePane();
    if (P.steps[i].id === "secure" && state.requestId && !state.token) { // the number is already bound to the case
      setSecureStatus("Enter the SMS code first: your number is now linked to this case.", "info");
      return;
    }
    if (P.steps[i].id === "form") { // keep what was typed: save before moving on
      btn.disabled = true;
      try { await saveForm(); } catch (e) { caseError(e); return; } finally { btn.disabled = false; }
    }
    P.cur = i + 1; save(); paint();
    if (i === last) { closePane(); layout(P.o); } else openStep(i + 1);
  });

  function fillGoal() {
    const sit = P.r.situation || {}, svc = service(sit);
    $("goal-quote").textContent = `“${P.goal}”`;
    $("answer").textContent = P.r.answer || "";
    const due = (P.r.checklist || []).find((c) => c.due);
    const rows = [["Procedure", svc.procedure], ["Where", sit.to_city && (sit.city_assumed ? `${sit.to_city} (assumed — say if not)` : sit.to_city)], ["Moving", sit.from_city && `${sit.from_city} → ${sit.to_city || "?"}`],
      ["Moving in", sit.move_in_date && fmtDate(sit.move_in_date)], ["First deadline", due && `${due.title}: ${due.due_label}`]];
    $("understood").replaceChildren(...rows.filter(([, v]) => v).flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
    $("voice-read-btn").dataset.text = [P.r.answer, ...P.steps.slice(1).map((s, k) => `${k + 1}. ${s.title}`)].join("\n");
    $("voice-read-btn").dataset.lang = sit.language || navigator.language || 'en-US';

    const searchTrans = P.r.search_transparency;
    const trans = P.r.transparency;
    if (searchTrans && searchTrans.length > 0) {
      $("transparency-box").classList.remove("hidden");
      const queries = searchTrans.map(st => st.query).filter(Boolean);
      $("transparency-queries").replaceChildren(...queries.map(q => el("li", {}, q)));
      const seenUrls = new Set();
      const sources = [];
      for (const st of searchTrans) {
        for (const p of (st.pages || [])) {
          if (!seenUrls.has(p.url)) {
            seenUrls.add(p.url);
            sources.push(p);
          }
        }
      }
      $("transparency-sources").replaceChildren(...sources.map(s => {
        const a = el("a", { class: "source-chip", href: s.url, target: "_blank", rel: "noopener" });
        a.append(el("span", { class: "source-title" }, s.title), el("span", { class: "source-date" }, `as of ${s.as_of}`));
        if (s.official === false) a.append(el("span", { class: "source-date" }, "· not an official site"));
        return a;
      }));
    } else if (trans) {
      $("transparency-box").classList.remove("hidden");
      $("transparency-queries").replaceChildren(...(trans.queries || []).map(q => el("li", {}, q)));
      $("transparency-sources").replaceChildren(...(trans.sources || []).map(s => {
        const a = el("a", { class: "source-chip", href: s.url, target: "_blank", rel: "noopener" });
        a.append(el("span", { class: "source-title" }, s.title), el("span", { class: "source-date" }, `as of ${s.as_of}`));
        if (s.official === false) a.append(el("span", { class: "source-date" }, "· not an official site"));
        return a;
      }));
    } else {
      const box = $("transparency-box");
      if (box) box.classList.add("hidden");
    }
  }

  function fillItem(n) {
    const item = n.item;
    $("item-due").textContent = item.due_label ? `Due · ${item.due_label}` : "";
    $("item-due").hidden = !item.due_label;
    $("item-detail").textContent = item.detail;
    const actions = [];
    if (n.type === "appointment") {
      let url = APPOINTMENT_URL;
      try { url = new URL(item.sources?.[0]?.url || APPOINTMENT_URL).href; } catch (_) { /* AI-provided url: fall back */ }
      actions.push(el("a", { class: "bc-ghost bc-ink", href: url, target: "_blank", rel: "noopener" }, `Book on ${new URL(url).host} ↗`),
        el("span", { class: "bc-faint-text" }, "We never book for you."));
    }
    $("item-actions").replaceChildren(...actions);
    $("item-sources").replaceChildren(...(item.sources || []).map((s) => {
      const a = el("a", { class: "source-chip", href: s.url, target: "_blank", rel: "noopener" });
      a.append(el("span", { class: "source-title" }, s.title), el("span", { class: "source-date" }, `as of ${s.as_of}`));
      if (s.official === false) a.append(el("span", { class: "source-date" }, "· not an official site"));
      return a;
    }));
  }

  // ----- form -----
  const editableFields = () => (state.schema?.fields || []).filter((f) => !f.sensitive && !f.signature);
  function fillForm() {
    const form = $("anmeldung-form");
    if (!form.dataset.case || form.dataset.case !== state.caseId) {
      form.dataset.case = state.caseId;
      const groups = {};
      editableFields().forEach((f) => { (groups[f.section] = groups[f.section] || []).push(f); });
      form.replaceChildren(...Object.entries(groups).map(([sec, fields]) => {
        const g = el("fieldset", { class: "bc-group" });
        const name = sec.replace(/_/g, " ");
        g.append(el("legend", {}, name.charAt(0).toUpperCase() + name.slice(1)));
        const grid = el("div", { class: "bc-grid" });
        fields.forEach((f) => {
          const label = el("label", { class: "bc-field", "data-key": f.key, "data-required": f.required ? "1" : "" });
          const cap = el("span", {}, `${f.label} · ${f.label_de}`);
          let input;
          if (f.type === "select") {
            input = el("select", { name: f.key });
            input.append(el("option", { value: "" }, "Select…"), ...(f.options || []).map((o) => el("option", { value: o }, o)));
          } else input = el("input", { name: f.key, type: f.type === "date" ? "date" : "text", autocomplete: "off" });
          input.value = state.formValues[f.key] || "";
          label.append(cap, input);
          grid.append(label);
        });
        g.append(grid);
        return g;
      }));
    }
    syncForm();
  }
  function syncForm() {
    const fields = editableFields();
    const filled = fields.filter((f) => state.formValues[f.key]).length;
    $("form-progress").textContent = `${filled} of ${fields.length}`;
    $("form-progress-fill").style.width = `${fields.length ? (100 * filled) / fields.length : 0}%`;
    $("anmeldung-form").querySelectorAll(".bc-field").forEach((l) => {
      const missing = l.dataset.required && !state.formValues[l.dataset.key];
      l.classList.toggle("missing", Boolean(missing));
      l.firstChild.textContent = l.firstChild.textContent.replace(/ · needed$/, "") + (missing ? " · needed" : "");
    });
  }
  $("anmeldung-form").addEventListener("input", (e) => {
    if (!e.target.name) return;
    state.formValues[e.target.name] = e.target.value;
    syncForm(); save();
  });
  async function saveForm() {
    const fields = Object.fromEntries(Object.entries(state.formValues || {}).filter(([k, v]) => v && editableFields().some((f) => f.key === k)));
    P.preview = await api(`/api/cases/${state.caseId}/form`, { method: "POST", body: JSON.stringify({ fields }) });
    return P.preview;
  }
  $("form-preview-link").addEventListener("click", async (e) => {
    e.preventDefault();
    const win = window.open("", "_blank");
    if (!win) { showError("Allow pop-ups to preview the PDF, or download it on the Review step.", $("pane-body")); return; }
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 30000);
    try {
      const p = await saveForm();
      if (!state.token) { win.location = p.pdf_url; return; }
      const res = await fetch(p.pdf_url, { headers: { Authorization: `Bearer ${state.token}` }, signal: ctrl.signal });
      if (!res.ok) throw new Error(`PDF failed: ${res.status}`);
      win.location = URL.createObjectURL(await res.blob());
    } catch (err) { win.close(); caseError(err); } finally { clearTimeout(timer); }
  });
  $("fill-demo-case").addEventListener("click", async () => {
    clearError($("pane-body"));
    const file = { kg1: "demo_case_kg1.json", wohngeld: "demo_case_wohngeld.json", "not-supported": "demo_case_bank.json" }[state.formId] || "demo_case.json";
    try {
      const demo = await api(`/${file}`);
      state.formValues = { ...state.formValues, ...demo.fields };
      $("anmeldung-form").querySelectorAll("[name]").forEach((i) => { i.value = state.formValues[i.name] || ""; });
      syncForm(); save();
    } catch (e) { showError(`Could not load demo case: ${e.message}`, $("pane-body")); }
  });

  // ----- secure fields (SMS) -----
  let resendTimer = 0;
  function fillSecure() {
    const unlocked = Boolean(state.token);
    $("verify-start").classList.toggle("hidden", unlocked || !$("verify-check").classList.contains("hidden"));
    if (unlocked) showSecureForm();
  }
  function codeBoxes(len) {
    const boxes = Array.from({ length: len }, (_, k) => el("input", { class: "bc-code", inputmode: "numeric",
      autocomplete: k ? "off" : "one-time-code", "aria-label": `Digit ${k + 1} of ${len}` }));
    const sync = () => {
      $("code").value = boxes.map((b) => b.value).join("");
      boxes.forEach((b) => b.classList.toggle("filled", Boolean(b.value)));
      if ($("code").value.length === len) $("verify-check").requestSubmit();
    };
    boxes.forEach((b, k) => {
      b.addEventListener("input", () => {
        const digits = b.value.replace(/\D/g, "");
        if (digits.length > 1) { // pasted or autofilled code
          digits.slice(0, len - k).split("").forEach((d, j) => { boxes[k + j].value = d; });
          boxes[Math.min(len, k + digits.length) - 1].focus();
        } else { b.value = digits; if (digits && k < len - 1) boxes[k + 1].focus(); }
        sync();
      });
      b.addEventListener("keydown", (e) => { if (e.key === "Backspace" && !b.value && k) boxes[k - 1].focus(); });
    });
    $("code-boxes").replaceChildren(...boxes);
    boxes[0].focus();
  }
  function startResend() {
    clearInterval(resendTimer);
    let left = 30;
    const tick = () => {
      if (left <= 0) {
        clearInterval(resendTimer);
        const b = el("button", { type: "button", class: "bc-link" }, "Resend code");
        b.addEventListener("click", () => $("verify-start").requestSubmit());
        $("resend").replaceChildren(b);
        return;
      }
      $("resend").textContent = `Resend in 0:${String(left--).padStart(2, "0")}`;
    };
    tick(); resendTimer = setInterval(tick, 1000);
  }
  function setSecureStatus(text, type = "info") {
    const container = $("secure-status-container");
    const status = $("secure-status");
    if (!text) {
      container.classList.add("hidden");
      status.textContent = "";
      return;
    }
    container.className = type;
    container.classList.remove("hidden");
    status.textContent = text;
  }

  $("verify-start").addEventListener("submit", guarded(async () => {
    const btn = $("btn-verify-start");
    btn.textContent = "Sending…";
    btn.disabled = true;
    try {
      const phone = $("phone").value.trim();
      const r = await api("/api/verify/start", { method: "POST", body: JSON.stringify({ case_id: state.caseId, phone }) });
      state.requestId = r.request_id;
      const live = r.mode === "live";
      $("code-sent-to").textContent = `Code sent to ${phone.slice(0, 3)} ••• ••• ${phone.slice(-4)}`;
      if (!live) setSecureStatus("Stub mode: use code 123456.", "info");
      else setSecureStatus("", "info");
      $("verify-start").classList.add("hidden");
      $("verify-check").classList.remove("hidden");
      codeBoxes(live ? 4 : 6); // Vonage Verify sends 4 digits; the stub accepts 123456
      startResend();
    } finally {
      btn.textContent = "Send code";
      btn.disabled = false;
    }
  }));
  $("verify-check").addEventListener("submit", guarded(async () => {
    const btn = $("btn-verify-check");
    btn.textContent = "Verifying…";
    btn.disabled = true;
    try {
      const r = await api("/api/verify/check", { method: "POST", body: JSON.stringify({ request_id: state.requestId, code: $("code").value }) });
      const lockBox = $("lock-box");
      if (!r.verified) {
        setSecureStatus("Wrong code. Try again.", "error");
        lockBox.classList.remove("denied"); // Reset animation
        void lockBox.offsetWidth; // Trigger reflow
        lockBox.classList.add("denied");
        $("code-boxes").querySelectorAll("input").forEach((b) => { b.value = ""; b.classList.remove("filled"); });
        $("code-boxes").querySelector("input")?.focus();
        return;
      }
      clearInterval(resendTimer);
      state.token = r.token;
      saveCaseToken(state.caseId, r.token);
      $("verify-check").classList.add("hidden");
      setSecureStatus("Access granted.", "success");
      lockBox.classList.remove("denied");
      lockBox.classList.add("granted");
      showSecureForm();
    } finally {
      btn.textContent = "Unlock";
      btn.disabled = false;
    }
  }));

  const backStart = $("back-to-graphs-start");
  if (backStart) backStart.addEventListener("click", closePane);
  const backCheck = $("back-to-graphs-check");
  if (backCheck) backCheck.addEventListener("click", closePane);

  function showSecureForm() {
    const form = $("secure-form");
    if (!form.childElementCount) {
      const grid = el("div", { class: "bc-grid" });
      grid.append(...(state.schema?.fields || []).filter((f) => f.sensitive).map((f) => {
        const label = el("label", { class: "bc-field" });
        label.append(el("span", {}, `${f.label} · ${f.label_de}`), el("input", { name: f.key, autocomplete: "off" }));
        return label;
      }));
      const actions = el("div");
      actions.append(el("button", { type: "submit", class: "bc-pill" }, "Save securely"));
      form.append(grid, actions);
    }
    form.classList.remove("hidden");
  }
  $("secure-form").addEventListener("submit", guarded(async (ev) => {
    const btn = ev.target.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      const fields = Object.fromEntries([...new FormData(ev.target)].filter(([, v]) => v));
      const r = await api(`/api/cases/${state.caseId}/secure-fields`, { method: "POST", body: JSON.stringify({ fields }) });
      setSecureStatus(`Saved: ${r.secure_fields_set.join(", ")}. Not sent to the AI.`, "success");
      ev.target.reset();
    } finally { btn.disabled = false; }
  }));

  // ----- review -----
  async function fillReview() {
    const rows = $("review-rows");
    rows.replaceChildren(el("div", { class: "bc-faint-text" }, "Preparing your form…"));
    try {
      const p = await saveForm();
      const count = (s) => p.fields.filter((f) => f.status === s).length;
      const row = (k, v, cls = "") => { const d = el("div", { class: `bc-status-row ${cls}` }); d.append(el("span", {}, k), v); return d; };
      const missing = p.fields.filter((f) => p.missing.includes(f.key)); // required only; optional blanks are fine
      rows.replaceChildren(
        row("Filled", el("span", { class: "bc-mono bc-ok" }, String(count("filled")))),
        row("Secure fields", el("span", { class: "bc-mono bc-faint" }, String(count("secure_link")))),
        row("Signature", el("span", { class: "bc-faint" }, "By hand")),
        ...missing.map((f) => {
          const fix = el("button", { type: "button", class: "bc-link bc-warn" }, "Fix");
          fix.addEventListener("click", () => openStep(idx("form")));
          return row(`${f.label} missing`, fix, "bc-warn");
        }),
      );
      $("pdf-link").href = p.pdf_url;
      renderOfficialDocs("official-docs", "official-pdf-btn", p.documents); // real government PDFs, if any
      renderNextSteps("review-next-steps", p.next_steps);
      const apptBtn = $("review-appt-link");
      if (apptBtn) {
        apptBtn.href = p.appointment_url || "#";
        apptBtn.classList.toggle("hidden", !p.appointment_url);
      }
      loadPdfFrame(p.pdf_url).catch((e) => console.warn("PDF frame:", e)); // never block the review
    } catch (e) { rows.replaceChildren(); caseError(e); }
  }
  protectPdfLink("pdf-link");
  protectDownloadBtn("official-pdf-btn");

  function fillEnd() { $("end-outcome").textContent = service(P.r.situation || {}).outcome; }

  // ---------- boot: restore a saved case, or prefill a draft ----------
  (async () => {
    const urlParams = new URLSearchParams(window.location.search);
    const scenario = urlParams.get("scenario");
    const DEMO_SCENARIOS = {
      bank: "I moved from Uzbekistan to Berlin. How do I open a bank account?",
      anmeldung: "I moved from Bonn to Berlin. How do I register?",
      kindergeld: "I have a new baby, how do I get kindergeld?",
      wohngeld: "I need help with rent."
    };

    if (scenario && DEMO_SCENARIOS[scenario]) {
      try { sessionStorage.removeItem(SAVE_KEY); } catch (_) { /* ignore */ }
      msg.value = DEMO_SCENARIOS[scenario];
      syncAsk();
      ask(DEMO_SCENARIOS[scenario]);
      return;
    }

    let saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(SAVE_KEY) || "null"); } catch (_) { /* ignore */ }
    let draft = "";
    try { draft = sessionStorage.getItem(DRAFT_KEY) || ""; sessionStorage.removeItem(DRAFT_KEY); } catch (_) { /* ignore */ }
    if (saved?.r?.case_id) {
      try {
        P.goal = saved.goal;
        await loadCase(saved.r, saved);
        $("intro").classList.add("hidden");
        showGraph(true);
        return;
      } catch (e) { console.warn("Could not restore the saved case:", e); }
    }
    msg.value = draft; syncAsk();
    msg.focus({ preventScroll: true });
  })();
}
