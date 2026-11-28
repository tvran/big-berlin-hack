// Amtshelfer frontend (lane:experience). Talks only to the /api contract in docs/ARCHITECTURE.md.
const $ = (id) => document.getElementById(id);
const state = { caseId: null, formId: null, schema: null, requestId: null, token: null };

async function api(path, opts = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 30000); // the live demo must not hang
  opts = { ...opts, signal: ctrl.signal };
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const res = await fetch(path, { ...opts, headers }).finally(() => clearTimeout(timer));
  if (!res.ok) {
    const errorId = res.headers.get("x-request-id");
    const errorIdText = errorId ? ` (Error id: ${errorId})` : "";
    throw new Error(`${res.status}: ${(await res.text()).slice(0, 200)}${errorIdText}`);
  }
  return res.json();
}
const el = (tag, attrs = {}, text = "") => {
  const e = document.createElement(tag);
  Object.entries(attrs).forEach(([k, v]) => e.setAttribute(k, v));
  if (text) e.textContent = text;
  return e;
};
const show = (id) => $(id).classList.remove("hidden");
const guarded = (fn) => async (ev) => {
  ev.preventDefault();
  try { await fn(ev); } catch (e) { 
    const errEl = $("secure-status") || $("case-secure-status") || $("case-save-status");
    if (errEl) errEl.textContent = `Error: ${e.message}`; 
  }
};

function renderModes(modes) {
  $("modes").replaceChildren(...Object.entries(modes).map(([k, v]) =>
    el("span", { class: v === "live" ? "live" : "stub", title: v }, `${k}: ${v === "live" ? "live" : "stub"}`)));
}

function renderJourneyNodes(items, startIndex = 0) {
  return items.map((item, i) => {
    const isCompleted = item.status === 'completed' || item.status === 'done';
    const actorClass = item.actor === 'system' ? 'system' : 'user';
    const statusClass = isCompleted ? 'completed' : 'upcoming';
    
    const li = el("li", { class: `journey-node ${actorClass} ${statusClass}` });
    const icon = el("div", { class: `journey-icon ${actorClass}` }, isCompleted ? '✓' : (startIndex + i + 1));
    const content = el("div", { class: "journey-content" });
    
    const labelText = [];
    if (isCompleted) labelText.push('Completed');
    if (item.actor) labelText.push(item.actor === 'system' ? 'System Action' : 'Your Action');
    
    if (labelText.length > 0) {
       content.append(el("div", { class: "journey-actor-label" }, labelText.join(' • ')));
    }

    const titleDiv = el("div", { class: "journey-title" });
    if (item.due_label && !isCompleted) {
       titleDiv.append(el("span", { class: "due badge" }, item.due_label));
    }
    titleDiv.append(el("strong", {}, item.title));
    
    content.append(titleDiv);
    content.append(el("div", { class: "journey-detail detail" }, item.detail));
    
    if (item.sources && item.sources.length > 0) {
      const src = el("div", { class: "source-chips" });
      item.sources.forEach((s) => {
        const chip = el("a", { class: "source-chip", href: s.url, target: "_blank", rel: "noopener" });
        chip.append(el("span", { class: "source-title" }, s.title), el("span", { class: "source-date" }, `as of ${s.as_of}`));
        src.append(chip);
      });
      content.append(src);
    }
    
    li.append(icon, content);
    return li;
  });
}

// Once a phone is bound, /pdf needs the Bearer token, which a plain link can't send.
function protectPdfLink(id) {
  const link = $(id);
  if (!link) return;
  link.addEventListener("click", async (ev) => {
    if (!state.token) return;
    ev.preventDefault();
    const win = window.open("", "_blank");
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 30000);
    try {
      const res = await fetch(link.href, { headers: { Authorization: `Bearer ${state.token}` }, signal: ctrl.signal });
      if (!res.ok) throw new Error(`PDF failed: ${res.status}`);
      win.location = URL.createObjectURL(await res.blob());
    } catch (e) { win?.close(); alert(e.message); } finally { clearTimeout(timer); }
  });
}

// Unlock token is per case, so a token from an earlier case never "unlocks" another case page.
const caseTokenKey = (caseId) => `caseToken:${caseId}`;
function saveCaseToken(caseId, token) { if (caseId && token) sessionStorage.setItem(caseTokenKey(caseId), token); }
function loadCaseToken(caseId) { return caseId ? sessionStorage.getItem(caseTokenKey(caseId)) : null; }
function clearCaseToken(caseId) { if (caseId) sessionStorage.removeItem(caseTokenKey(caseId)); }

async function loadForm() {
  state.schema = await api(`/api/forms/${state.formId}`);
  const form = $("anmeldung-form");
  state.formValues = state.formValues || {};
  
  const sectionsData = {};
  state.schema.fields.filter((f) => !f.sensitive && !f.signature).forEach((f) => {
    if (!sectionsData[f.section]) sectionsData[f.section] = [];
    sectionsData[f.section].push(f);
  });
  const sectionKeys = Object.keys(sectionsData);
  let currentIdx = 0;

  const renderSection = () => {
    form.replaceChildren();
    const secKey = sectionKeys[currentIdx];
    const fieldset = el("fieldset");
    fieldset.append(el("legend", {}, secKey.replace("_", " ")));
    
    sectionsData[secKey].forEach((f) => {
      const label = el("label", {}, `${f.label} (${f.label_de})${f.required ? " *" : ""}`);
      const attrs = { name: f.key };
      if (f.required) attrs.required = "required";
      let input;
      if (f.type === "select") {
        input = el("select", attrs);
        input.append(el("option", { value: "" }, "-"), ...f.options.map((o) => el("option", { value: o }, o)));
        if (state.formValues[f.key]) input.value = state.formValues[f.key];
      } else {
        input = el("input", { ...attrs, type: f.type === "date" ? "date" : "text" });
        if (state.formValues[f.key]) input.value = state.formValues[f.key];
      }
      label.append(input);
      fieldset.append(label);
    });
    form.append(fieldset);

    const controls = el("div", { style: "display: flex; gap: 1rem; margin-top: 1rem;" });
    if (currentIdx > 0) {
      const prevBtn = el("button", { type: "button", class: "secondary-btn" }, "Previous");
      prevBtn.addEventListener("click", () => {
        Object.assign(state.formValues, Object.fromEntries([...new FormData(form)]));
        currentIdx--;
        renderSection();
      });
      controls.append(prevBtn);
    }
    
    if (currentIdx < sectionKeys.length - 1) {
      const nextBtn = el("button", { type: "button" }, "Next");
      nextBtn.addEventListener("click", async () => {
        if (!form.reportValidity()) return;
        Object.assign(state.formValues, Object.fromEntries([...new FormData(form)]));
        try {
          const fields = Object.fromEntries([...new FormData(form)].filter(([, v]) => v));
          await api(`/api/cases/${state.caseId}/form`, { method: "POST", body: JSON.stringify({ fields }) });
          currentIdx++;
          renderSection();
        } catch (e) { alert(e.message); }
      });
      controls.append(nextBtn);
    } else {
      const submitBtn = el("button", { type: "submit" }, "Prepare for review");
      controls.append(submitBtn);
    }
    form.append(controls);
  };
  
  renderSection();
  show("step-form");
}

if ($("ask-form")) {
  $("ask-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = { message: $("message").value, move_in_date: $("move-in").value || null };
    const inputs = [$("ask-btn"), $("message"), $("move-in")];
    const setBusy = (busy) => inputs.forEach((i) => { if (i) i.disabled = busy; });
    try {
      setBusy(true);
      ["step-checklist", "step-form", "step-preview", "step-secure"].forEach((id) => $(id).classList.add("hidden"));
      show("step-loading");
      const r = await api("/api/ask", { method: "POST", body: JSON.stringify(body) });
      $("step-loading").classList.add("hidden");
      state.caseId = r.case_id; state.formId = r.form_id;
      // Same tab on purpose: sessionStorage (the unlock token) is per-tab and is not copied into a noopener/_blank tab.
      if ($("case-page-link")) {
        $("case-page-link").href = `case.html?id=${encodeURIComponent(state.caseId)}`;
        $("case-page-link-wrap").classList.remove("hidden");
      }
      // Carry what the user already told us into the form so they don't type it twice.
      const sit = r.situation || {};
      state.formValues = state.formValues || {};
      [["move_in_date", sit.move_in_date], ["new_city", sit.to_city], ["prev_city", sit.from_city]]
        .forEach(([k, v]) => { if (v && !state.formValues[k]) state.formValues[k] = v; });
      renderModes(r.mode);
      $("answer").textContent = r.answer;
      $("checklist").classList.add("journey-graph");
      $("checklist").replaceChildren(...renderJourneyNodes(r.checklist));
      show("step-checklist");
      await loadForm();
    } catch (e) {
      $("step-loading").classList.add("hidden");
      alert(e.message);
    } finally {
      setBusy(false);
    }
  });

  $("anmeldung-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const fields = Object.fromEntries([...new FormData(ev.target)].filter(([, v]) => v));
    try {
      const p = await api(`/api/cases/${state.caseId}/form`, { method: "POST", body: JSON.stringify({ fields }) });
      $("preview").replaceChildren(...p.fields.map((f) => {
        const tr = el("tr");
        tr.append(el("td", {}, f.label_de), el("td", { class: f.status }, f.value || "missing"));
        return tr;
      }));
      $("pdf-link").href = p.pdf_url;
      $("appt-link").href = p.appointment_url;
      $("next-steps").replaceChildren(...p.next_steps.map((s) => el("li", {}, `${s.title}: ${s.detail}`)));
      show("step-preview"); show("step-secure");
    } catch (e) { alert(e.message); }
  });

  protectPdfLink("pdf-link");

  $("verify-start").addEventListener("submit", guarded(async (ev) => {
    const r = await api("/api/verify/start", { method: "POST", body: JSON.stringify({ case_id: state.caseId, phone: $("phone").value }) });
    state.requestId = r.request_id;
    $("secure-status").textContent = r.mode === "live" ? "Code sent by SMS." : "Stub mode: use code 123456.";
    show("verify-check");
  }));

  $("verify-check").addEventListener("submit", guarded(async (ev) => {
    const r = await api("/api/verify/check", { method: "POST", body: JSON.stringify({ request_id: state.requestId, code: $("code").value }) });
    if (!r.verified) { $("secure-status").textContent = "Wrong code."; return; }
    state.token = r.token;
    saveCaseToken(state.caseId, r.token);
    const form = $("secure-form");
    form.replaceChildren(...state.schema.fields.filter((f) => f.sensitive).map((f) => {
      const label = el("label", {}, `${f.label} (${f.label_de})`);
      label.append(el("input", { name: f.key, autocomplete: "off" }));
      return label;
    }), el("button", { type: "submit" }, "Save securely"));
    show("secure-form");
    $("secure-status").textContent = "Unlocked.";
  }));

  $("secure-form").addEventListener("submit", guarded(async (ev) => {
    const fields = Object.fromEntries([...new FormData(ev.target)].filter(([, v]) => v));
    const r = await api(`/api/cases/${state.caseId}/secure-fields`, { method: "POST", body: JSON.stringify({ fields }) });
    $("secure-status").textContent = `Saved: ${r.secure_fields_set.join(", ")}. Not sent to the AI.`;
  }));
}

if ($("case-app")) {
  const urlParams = new URLSearchParams(window.location.search);
  state.caseId = urlParams.get('id');
  if (!state.caseId) {
    $("case-secure-status").textContent = "Error: No case ID in URL (?id=...).";
  }

  protectPdfLink("case-pdf-link");

  const savedToken = loadCaseToken(state.caseId);
  if (savedToken && state.caseId) {
    state.token = savedToken;
    $("case-secure-status").textContent = "Unlocked.";
    show("case-content");
    $("case-lock").classList.add("hidden");
    loadCaseDetails().catch(e => {
      clearCaseToken(state.caseId);
      state.token = null;
      $("case-content").classList.add("hidden");
      $("case-lock").classList.remove("hidden");
      $("case-secure-status").textContent = "Session expired, please unlock again.";
    });
  }

  $("case-verify-start").addEventListener("submit", guarded(async (ev) => {
    if (!state.caseId) throw new Error("No case ID");
    const r = await api("/api/verify/start", { method: "POST", body: JSON.stringify({ case_id: state.caseId, phone: $("case-phone").value }) });
    state.requestId = r.request_id;
    $("case-secure-status").textContent = r.mode === "live" ? "Code sent by SMS." : "Stub mode: use code 123456.";
    show("case-verify-check");
  }));

  $("case-verify-check").addEventListener("submit", guarded(async (ev) => {
    const r = await api("/api/verify/check", { method: "POST", body: JSON.stringify({ request_id: state.requestId, code: $("case-code").value }) });
    if (!r.verified) { $("case-secure-status").textContent = "Wrong code."; return; }
    state.token = r.token;
    saveCaseToken(state.caseId, r.token);
    $("case-secure-status").textContent = "Unlocked.";
    show("case-content");
    $("case-lock").classList.add("hidden");
    await loadCaseDetails();
  }));
  
  $("case-secure-form").addEventListener("submit", guarded(async (ev) => {
    const fields = Object.fromEntries([...new FormData(ev.target)].filter(([, v]) => v));
    const r = await api(`/api/cases/${state.caseId}/secure-fields`, { method: "POST", body: JSON.stringify({ fields }) });
    $("case-save-status").textContent = `Saved: ${r.secure_fields_set.join(", ")}. Not sent to the AI.`;
    await loadCaseDetails();
  }));

  $("case-qa-form").addEventListener("submit", guarded(async (ev) => {
    const input = $("case-qa-input");
    const question = input.value.trim();
    if (!question) return;
    const btn = $("case-qa-btn");
    btn.disabled = true;

    const hist = $("case-qa-history");
    const qEl = el("div", { style: "margin-bottom: 0.5rem;" }, `Q: ${question}`);
    const aEl = el("div", { class: "hint", style: "margin-bottom: 1rem;" }, "Asking...");
    hist.append(qEl, aEl);

    try {
      const r = await api(`/api/cases/${state.caseId}/followup`, {
        method: "POST",
        body: JSON.stringify({ message: question }),
      });
      aEl.classList.remove("hint");
      aEl.textContent = `A: ${r.answer}`;
      input.value = ""; // only clear on success so a failed question isn't lost

      const items = r.new_checklist_items || [];
      const list = $("case-checklist");
      list.classList.add("journey-graph");
      renderJourneyNodes(items, list.children.length).forEach(node => list.append(node));
    } catch (e) {
      // guarded() writes to #case-secure-status, which is hidden once unlocked; show the error inline.
      aEl.classList.remove("hint");
      aEl.textContent = `Error: ${e.message}`;
    } finally {
      btn.disabled = false;
    }
  }));

  async function loadCaseDetails() {
    const c = await api(`/api/cases/${state.caseId}`);
    const sit = c.situation;
    $("case-situation").textContent = `Service: ${sit.service}. Moving ${sit.from_city ? 'from ' + sit.from_city : ''} to ${sit.to_city || ''} ${sit.move_in_date ? 'on ' + sit.move_in_date : ''}. People: ${sit.people}`;
    
    $("case-checklist").classList.add("journey-graph");
    $("case-checklist").replaceChildren(...renderJourneyNodes(c.checklist));

    $("case-reminders").replaceChildren(...c.reminders.map((r) => {
      return el("li", {}, `${new Date(r.send_at).toLocaleString()}: ${r.text} (${r.status})`);
    }));

    if (c.preview) {
      state.formId = c.preview.form_id;
      $("case-preview").replaceChildren(...c.preview.fields.map((f) => {
        const tr = el("tr");
        tr.append(el("td", {}, f.label_de), el("td", { class: f.status }, f.value || "missing"));
        return tr;
      }));
      $("case-pdf-link").href = c.preview.pdf_url;
      $("case-appt-link").href = c.preview.appointment_url;
      
      if (!state.schema) {
        state.schema = await api(`/api/forms/${state.formId}`);
      }
      
      const form = $("case-secure-form");
      form.replaceChildren(...state.schema.fields.filter((f) => f.sensitive).map((f) => {
        const label = el("label", {}, `${f.label} (${f.label_de})`);
        const input = el("input", { name: f.key, autocomplete: "off" });
        if (c.secure_fields_set.includes(f.key)) {
          input.placeholder = "(already saved, enter to update)";
        }
        label.append(input);
        return label;
      }), el("button", { type: "submit" }, "Save securely"));
    } else {
      $("case-preview").replaceChildren(el("tr", {}, el("td", {colspan: 2}, "Form not started yet.")));
    }
  }
}

api("/api/health").then((h) => renderModes(h.integrations)).catch(() => {});
