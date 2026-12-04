"use strict";
// Property Check UI. Vanilla JS, no build step.
// All data goes into the DOM through textContent (via h()), never innerHTML.

const FLAG_LABELS = {
  owner_mismatch: "Land record shows a different owner than the latest deed",
  partial_khasra_sale: "Part of this khasra was sold off as a plot",
  sale_with_active_charge: "Sold while the seller's loan was still open",
  multiple_active_charges: "More than one active loan on this property",
  charge_amount_mismatch: "CERSAI and MCA21 disagree on the loan amount",
  charge_only_in_mca21: "Loan filed with MCA21 but not with CERSAI",
  ownership_date_conflict: "Land record and sale deed disagree on when ownership changed",
};
const SIGNAL_LABELS = {
  record_id: "Record ID", registration_number: "Registration number", khasra: "Village and khasra",
  partial_parcel: "Part of a parcel", address: "Address", location: "PIN code",
  ownership_on_loan_date: "Borrower owned it on the loan date", ownership_ever: "Borrower ever recorded here",
  same_loan_other_registry: "Same loan in the other registry", borrower_property: "Borrower's own properties",
};
const OUTCOME_LABELS = {
  auto: "Linked automatically", review: "Held for human review", unmatched: "Not matched",
  confirmed: "Confirmed by a reviewer", rejected: "Rejected by a reviewer",
};
const INPUT_TYPES = {
  registration_no: "DORIS registration number", cin: "Company CIN", khasra: "Village and khasra",
  address: "Address", name: "Owner or company name",
};
const AUDIT_ACTIONS = {
  login: "Signed in", login_failed: "Failed sign-in", logout: "Signed out",
  sync_queued: "Queued a sync", schema_accepted: "Accepted new source fields",
  search: "Search", view_report: "Viewed report", review_confirm: "Confirmed link",
  review_reject: "Rejected link", review_reopen: "Undid decision",
  matching_activate: "Changed matching settings",
  search_denied: "Search refused", report_denied: "Report refused", audit_viewed: "Viewed audit log",
  notice_acknowledged: "Acknowledged privacy notice", privacy_policy_activated: "Changed privacy policy",
  privacy_request_created: "Opened privacy request", privacy_request_status: "Privacy request status",
  privacy_request_note: "Privacy request note", privacy_request_reply: "Requester replied",
  privacy_request_withdrawn: "Withdrew privacy request", privacy_request_viewed: "Viewed privacy request",
  privacy_document_added: "Uploaded document", privacy_document_downloaded: "Downloaded document",
  privacy_account_erased: "Erased account", privacy_erasure_blocked: "Erasure blocked (legal hold)",
  privacy_account_corrected: "Corrected account", privacy_my_data_viewed: "Viewed own data",
  privacy_incident_created: "Recorded incident", privacy_incident_updated: "Updated incident",
  retention_previewed: "Previewed retention", retention_executed: "Ran retention",
  legal_hold_placed: "Placed legal hold", legal_hold_released: "Released legal hold",
  access_review_viewed: "Viewed access review", access_review_signed_off: "Signed off access review",
  organisation_created: "Created organisation", organisation_suspended: "Suspended organisation",
  organisation_activated: "Reactivated organisation", user_organisation_changed: "Changed user's organisation",
  mfa_failed: "Wrong two-factor code", mfa_recovery_used: "Used a recovery code", account_locked: "Account locked",
  login_sso: "Signed in with SSO", sso_failed: "SSO sign-in failed", credential_stuffing: "Many accounts tried from one IP",
  session_suspicious: "Suspicious session", rate_limited: "Rate limit hit", access_denied_burst: "Burst of refused requests",
  admin_route_denied: "Non-admin tried an admin page", unusual_search: "Unusual search volume",
  unusual_reports: "Unusual report volume", mfa_enrolled: "Two-factor turned on", mfa_disabled: "Two-factor turned off",
  mfa_reset: "Two-factor reset", recovery_codes_regenerated: "New recovery codes", session_revoked: "Session ended",
  sessions_revoked_all: "Sessions ended", user_role_changed: "Role changed", user_active_changed: "Account (de)activated",
  user_unlocked: "Account unlocked", security_viewed: "Viewed security dashboard", mfa_keys_rotated: "Two-factor keys rotated",
};
const VIEWS = ["notice", "mfa", "search", "review", "audit", "sources", "privacy", "padmin", "security", "sadmin"];
const STATUS_LABELS = {
  ok: "OK", never_synced: "Never synced", running: "Syncing", failed: "Failed", auth_failed: "Credentials refused",
  schema_changed: "Fields changed: import blocked", disabled: "Disabled", not_configured: "Not configured",
  quota_exceeded: "Monthly limit reached",
  queued: "Queued", succeeded: "Succeeded", schema_blocked: "Blocked: fields changed", skipped: "Skipped",
};
const STATUS_TONE = {
  ok: "ok", succeeded: "ok", running: "info", queued: "info", never_synced: "", disabled: "", skipped: "",
  not_configured: "medium", failed: "high", auth_failed: "high", schema_changed: "high", schema_blocked: "high",
  quota_exceeded: "medium",
};
function fmtWhen(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString("en-IN", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}
const SOURCE_NAMES = { DORIS: "DORIS (deeds)", DLRC: "DLRC (land records)", CERSAI: "CERSAI", MCA21: "MCA21" };

const state = { me: null, meta: null, lastSearch: null };

// ---------------------------------------------------------------- helpers
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (sel) => document.querySelector(sel);
const inr = (n) => (n === null || n === undefined ? "–" : "₹" + Number(n).toLocaleString("en-IN"));
function crore(n) {
  if (!n) return "₹0";
  if (n >= 1e7) return `₹${(n / 1e7).toLocaleString("en-IN", { maximumFractionDigits: 2 })} crore`;
  if (n >= 1e5) return `₹${(n / 1e5).toLocaleString("en-IN", { maximumFractionDigits: 2 })} lakh`;
  return inr(n);
}
function fmtDate(iso) {
  if (!iso) return "–";
  const d = new Date(iso + "T00:00:00");
  return isNaN(d) ? iso : d.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
}
const store = {
  get(k) { try { return sessionStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { sessionStorage.setItem(k, v); } catch { /* private mode: fine */ } },
};

class AuthError extends Error {}

function errorMessage(body, status) {
  if (typeof body.detail === "string") return body.detail;
  if (Array.isArray(body.detail)) return "Some of what you entered isn't valid. Check it and try again.";
  return `Request failed (${status})`;
}

async function handle(res) {
  const body = await res.json().catch(() => ({}));
  if (res.status === 401 && state.me) { state.me = null; showLogin("Your session has ended. Sign in again."); }
  if (res.status === 403 && res.headers.get("X-Denial-Code") === "mfa_enrolment_required" && state.me) {
    state.me.session = { ...(state.me.session || {}), restricted: "mfa_enrolment" };
    location.hash = "#security";
  }
  if (res.status === 401) throw new AuthError(errorMessage(body, res.status));
  if (!res.ok) throw new Error(errorMessage(body, res.status));
  return body;
}

async function api(path, params) {
  const url = new URL(path, location.origin);
  for (const [k, v] of Object.entries(params || {})) url.searchParams.set(k, v);
  return handle(await fetch(url, { credentials: "same-origin" }));
}

async function post(path, body) {
  return handle(await fetch(path, {
    method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": state.me?.csrf || "" },
    body: JSON.stringify(body || {}),
  }));
}

function context() {
  const ref = $("#ref").value.trim();
  return ref ? { purpose: $("#purpose").value, ref } : { purpose: $("#purpose").value };
}
function purposeInfo() {
  return (state.meta?.purpose_details || []).find((p) => p.key === $("#purpose").value) || null;
}
function updatePurpose() {
  const p = purposeInfo();
  $("#purpose-desc").textContent = p ? p.description : "";
  $("#ref-field").hidden = !(p && (p.requires_reference || p.reference_label));
  $("#ref-label").textContent = p ? `${p.reference_label || "Reference"}${p.requires_reference ? " (required)" : " (optional)"}` : "";
  $("#ref").required = !!(p && p.requires_reference);
}
function showFormError(msg) {
  const el = $("#form-error");
  el.textContent = msg || "";
  el.hidden = !msg;
}
function contextError() {
  const { purpose } = context();
  if (!purpose) return "Choose a purpose. Every search is logged with who searched and why.";
  const p = purposeInfo();
  if (p && p.requires_reference && !$("#ref").value.trim()) return `Enter the ${p.reference_label.toLowerCase()}.`;
  return null;
}

function guessType(q) {
  const s = q.trim();
  if (!s) return null;
  if (/^\d{4}\/SR-[IVX]+\/\d+\/\d+$/i.test(s)) return "registration_no";
  if (/^[UL]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}$/i.test(s)) return "cin";
  if (/\/\/|khasra/i.test(s)) return "khasra";
  if (/\bplot\s*(no\.?)?\s*\d+|\b[A-Z]\s*[-\/ ]\s*\d+\b/i.test(s)) return "address";
  return "name";
}

// ---------------------------------------------------------------- routing
function showLogin(message) {
  for (const v of VIEWS) $(`#view-${v}`).hidden = true;
  $("#view-login").hidden = false;
  $("#tabs").hidden = true;
  $("#userbox").hidden = true;
  // Notices belong to the session that just ended; never show them to the next person who signs in.
  for (const el of document.querySelectorAll(".status-msg")) { el.textContent = ""; el.hidden = true; }
  if (message !== undefined) {  // a redraw with no message keeps the one already shown
    const err = $("#login-error");
    err.textContent = message;
    err.hidden = !message;
  }
  $("#email").focus();
}

function showUser() {
  const me = state.me;
  $("#view-login").hidden = true;
  $("#tabs").hidden = false;
  $("#userbox").hidden = false;
  $("#user-name").textContent = me.user.name;
  $("#user-role").textContent = me.user.role_label;
  $("#user-org").textContent = me.user.organisation ? me.user.organisation.name : "";
  document.querySelector('.tabs a[data-tab="review"]').hidden = !me.can.review;
  document.querySelector('.tabs a[data-tab="audit"]').hidden = !me.can.audit;
  document.querySelector('.tabs a[data-tab="sources"]').hidden = !me.can.sources;
  document.querySelector('.tabs a[data-tab="padmin"]').hidden = !me.can.privacy_admin;
  document.querySelector('.tabs a[data-tab="sadmin"]').hidden = !me.can.security_admin;
  const restricted = !!(me.session && me.session.restricted);
  document.querySelectorAll(".tabs a").forEach((a) => {
    if (restricted && a.dataset.tab !== "security") a.hidden = true;
  });
}

async function showNotice() {
  for (const v of VIEWS) $(`#view-${v}`).hidden = v !== "notice";
  $("#tabs").hidden = true;
  try {
    const n = await api("/api/privacy/notice");
    $("#notice-version").textContent = `Version ${n.version}.`;
    $("#notice-text").replaceChildren(...n.text.split(/\n\s*\n/).map((para) => h("p", {}, para.trim())),
      n.grievance_contact ? h("p", { class: "muted" }, n.grievance_contact) : null);
    $("#notice-ack").onclick = async () => {
      try {
        await post("/api/privacy/notice/acknowledge", { version: n.version });
        state.me.notice.required = false;
        $("#tabs").hidden = false;
        route();
      } catch (e) {
        $("#notice-error").textContent = e.message;
        $("#notice-error").hidden = false;
      }
    };
    $("#notice-ack").focus();
  } catch (e) {
    $("#notice-text").replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}

function route() {
  if (!state.me) return showLogin();
  const restricted = !!(state.me.session && state.me.session.restricted);
  if (!restricted && state.me.notice && state.me.notice.required) return showNotice();
  const hash = location.hash.replace(/^#/, "") || "search";
  const [view, arg] = hash.split("/");
  let name = [...VIEWS, "property"].includes(view) ? view : "search";
  if ((name === "review" && !state.me.can.review) || (name === "audit" && !state.me.can.audit)
      || (name === "sources" && !state.me.can.sources) || (name === "padmin" && !state.me.can.privacy_admin)
      || (name === "sadmin" && !state.me.can.security_admin)
      || name === "notice" || name === "mfa") name = "search";
  if (restricted) name = "security";   // two-factor must be set up first
  const tab = name === "property" ? "search" : name;
  for (const v of VIEWS) $(`#view-${v}`).hidden = v !== tab;
  if (name !== "sources") clearTimeout(state.sourcesTimer);
  document.querySelectorAll(".tabs a").forEach((a) => {
    if (a.dataset.tab === tab) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  if (name === "review") loadReview();
  if (name === "audit") loadAudit();
  if (name === "sources") loadSources();
  if (name === "privacy") loadPrivacy(arg);
  if (name === "padmin") loadPrivacyAdmin(arg);
  if (name === "security") loadSecurity();
  if (name === "sadmin") loadSecurityAdmin(arg);
  if (name === "property" && arg) openReport(arg);
  if (name === "search" && !arg && state.lastSearch) renderResults(state.lastSearch);
}

// ---------------------------------------------------------------- search
async function runSearch(q) {
  const err = contextError();
  if (err) { showFormError(err); $("#purpose").focus(); return; }
  if (!q.trim()) { showFormError("Enter an address, name, khasra, registration number or CIN."); $("#q").focus(); return; }
  showFormError(null);
  const btn = $("#search-btn");
  btn.disabled = true;
  $("#results").replaceChildren(h("div", { class: "loading" }, "Searching DORIS, DLRC, CERSAI and MCA21…"));
  try {
    const data = await api("/api/search", { q, ...context() });
    state.lastSearch = data;
    if (data.results.length === 1) {
      const target = `#property/${data.results[0].pid}`;
      if (location.hash === target) openReport(data.results[0].pid);
      else location.hash = target;
    } else {
      if (location.hash !== "#search") history.pushState(null, "", "#search");
      renderResults(data);
    }
  } catch (e) {
    $("#results").replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  } finally {
    btn.disabled = false;
  }
}

function warningBadges(w) {
  const out = [];
  if (w.high) out.push(h("span", { class: "badge high" }, `${w.high} high`));
  if (w.medium) out.push(h("span", { class: "badge medium" }, `${w.medium} medium`));
  if (w.info) out.push(h("span", { class: "badge info" }, `${w.info} info`));
  if (!out.length) out.push(h("span", { class: "badge ok" }, "No warnings"));
  return out;
}

function renderResults(data) {
  const box = $("#results");
  const head = h("div", { class: "results-head" },
    h("p", {}, `${data.results.length} ${data.results.length === 1 ? "property" : "properties"} for `,
      h("strong", {}, `“${data.query}”`), ` · searched as ${INPUT_TYPES[data.input_type] || data.input_type}`));
  if (!data.results.length) {
    box.replaceChildren(head, h("div", { class: "empty" },
      h("p", {}, "No matching property in the connected registries."),
      h("p", { class: "muted" }, "Check the spelling, or search by another detail such as the address or khasra number.")));
    return;
  }
  const list = h("ul", { class: "result-list" }, data.results.map((r) =>
    h("li", {}, h("button", { class: "result", type: "button", onclick: () => { location.hash = `#property/${r.pid}`; } },
      h("div", { class: "result-top" },
        h("span", { class: "result-addr" }, r.address),
        h("span", { class: "badges" },
          h("span", { class: "badge" }, r.kind === "rural" ? "Rural" : "Urban"),
          r.active_loans ? h("span", { class: "badge info" }, `${r.active_loans} active loan${r.active_loans > 1 ? "s" : ""}`) : null,
          warningBadges(r.warnings))),
      h("span", { class: "result-meta" }, `Owner: ${r.owners.join(", ") || "unknown"} · ${r.pid}`)))));
  box.replaceChildren(head, list);
}

// ---------------------------------------------------------------- report
async function openReport(pid) {
  const box = $("#results");
  const err = contextError();
  if (err) {
    box.replaceChildren(h("div", { class: "empty" }, h("p", {}, err), h("p", { class: "muted" }, "Set it above, then open the report again.")));
    showFormError(err);
    return;
  }
  box.replaceChildren(h("div", { class: "loading" }, "Building the report…"));
  try {
    const p = await api(`/api/property/${encodeURIComponent(pid)}`, context());
    box.replaceChildren(renderReport(p));
    box.querySelector("h2")?.focus({ preventScroll: true });
    requestAnimationFrame(() => window.scrollTo({ top: box.getBoundingClientRect().top + window.scrollY - 12 }));
  } catch (e) {
    box.replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}

function verdict(p) {
  const hi = p.flags.filter((f) => f.severity === "high").length;
  const med = p.flags.filter((f) => f.severity === "medium").length;
  if (hi) return ["high", `${hi} high-severity warning${hi > 1 ? "s" : ""}. Verify with the registries before relying on this record.`];
  if (med) return ["medium", `${med} warning${med > 1 ? "s" : ""} to check before relying on this record.`];
  if (p.loans.some((l) => l.needs_review)) return ["medium", "One or more linked records are awaiting manual review."];
  return ["ok", p.active_loans
    ? `No warnings. ${p.active_loans} active loan${p.active_loans > 1 ? "s" : ""} on record.`
    : "No warnings and no active loans found in the connected registries."];
}

function renderReport(p) {
  const [tone, text] = verdict(p);
  const backBtn = state.lastSearch && state.lastSearch.results.length > 1
    ? h("button", { class: "btn", type: "button", onclick: () => { location.hash = "#search"; } }, "← All results") : null;

  const head = h("div", { class: "report-head" },
    h("div", {},
      h("p", { class: "eyebrow" }, `${p.kind === "rural" ? "Rural land" : "Urban property"} · ${p.pid}`),
      h("h2", { tabindex: "-1" }, p.address),
      p.khasra ? h("p", { class: "muted" }, `Village ${p.village} · Khasra ${p.khasra} · ${p.area_bigha_biswa} bigha-biswa`) : null),
    h("div", { class: "report-actions" }, backBtn,
      h("button", { class: "btn", type: "button", onclick: () => window.print() }, "Print / save PDF")));

  const facts = h("dl", { class: "facts" },
    h("div", {}, h("dt", {}, "Current owner"), h("dd", {}, p.owners.join(", ") || "Unknown")),
    h("div", {}, h("dt", {}, "Active loans"), h("dd", {}, p.active_loans ? `${p.active_loans} · ${crore(p.active_loan_total)}` : "None")),
    h("div", {}, h("dt", {}, "Last transfer"), h("dd", {}, fmtDate(p.last_transfer))),
    h("div", {}, h("dt", {}, "Records linked"), h("dd", {}, `${p.sources.length} from ${new Set(p.sources.map((s) => s.source)).size} registries`)));

  const flags = h("section", { class: "section", "aria-labelledby": "h-warn" },
    h("h3", { id: "h-warn" }, "Warnings"),
    p.flags.length
      ? h("ul", { class: "flags" }, p.flags.map((f) => h("li", { class: `flag ${f.severity}` },
          h("div", { class: "flag-title" }, h("span", { class: `badge ${f.severity}` }, f.severity), FLAG_LABELS[f.type] || f.type),
          h("p", {}, f.detail))))
      : h("p", { class: "muted" }, "None. No conflicts found between the connected registries."));

  const ownership = h("section", { class: "section", "aria-labelledby": "h-own" },
    h("h3", { id: "h-own" }, "Ownership"),
    h("div", { class: p.dlrc_owners.length ? "two-col" : "" },
      h("div", { class: "panel" }, h("h4", {}, "Per latest deed (DORIS)"),
        p.deeds.length ? h("ul", {}, p.owners.map((o) => h("li", {}, o))) : h("p", { class: "muted" }, "No registered deed found.")),
      p.dlrc_owners.length ? h("div", { class: "panel" }, h("h4", {}, "Per land record (DLRC)"),
        h("ul", {}, p.dlrc_owners.map((o) => h("li", {}, `${o.name} — share ${o.share}`))),
        h("p", { class: "muted" }, `Last mutation: ${fmtDate(p.dlrc_owners[0].mutation_date)}`)) : null));

  const title = h("section", { class: "section", "aria-labelledby": "h-title" },
    h("h3", { id: "h-title" }, "Chain of title"),
    p.deeds.length
      ? h("ol", { class: "timeline" }, p.deeds.map((d) => h("li", {},
          h("div", { class: "when" }, `${fmtDate(d.date)} · ${d.type}${d.partial ? " · part of khasra" : ""}`),
          h("div", { class: "what" }, `${d.sellers.join(", ")} → ${d.buyers.join(", ")}`),
          h("div", {}, h("span", { class: "ref" }, d.ref), d.consideration ? ` · ${inr(d.consideration)}` : ""))))
      : h("p", { class: "muted" }, "No deeds in DORIS. Ownership comes from the DLRC land record only."));

  const loans = h("section", { class: "section", "aria-labelledby": "h-loans" },
    h("h3", { id: "h-loans" }, "Loans and charges"),
    p.loans.length
      ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Status", "Lender", "Borrower", "Amount", "Created", "Closed", "Filed with"].map((c) => h("th", { scope: "col" }, c)))),
          h("tbody", {}, p.loans.map((l) => h("tr", {},
            h("td", {}, h("span", { class: `badge ${l.active ? "info" : ""}` }, l.active ? "Active" : "Closed"),
              l.needs_review ? h("span", { class: "badge medium" }, "Needs review") : null),
            h("td", {}, l.lender),
            h("td", {}, l.borrower),
            h("td", { class: "num" }, Object.entries(l.amounts).map(([s, a]) => h("div", {}, `${inr(a)} `, h("span", { class: "muted" }, s)))),
            h("td", { class: "num" }, fmtDate(l.created)),
            h("td", { class: "num" }, l.satisfied ? fmtDate(l.satisfied) : "–"),
            h("td", {}, Object.entries(l.refs).map(([s, r]) => h("span", { class: "ref" }, `${s} ${r}`))))))))
      : h("p", { class: "muted" }, "No registered loans found in CERSAI or MCA21."));

  const sources = h("section", { class: "section" },
    h("details", {},
      h("summary", {}, `Source records and why they were linked (${p.sources.length})`),
      h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Registry", "Record", "Link", "Confidence", "Reason"].map((c) => h("th", { scope: "col" }, c)))),
        h("tbody", {}, p.sources.map((s) => h("tr", {},
          h("td", {}, SOURCE_NAMES[s.source] || s.source),
          h("td", {}, h("span", { class: "ref" }, s.ref)),
          h("td", {}, h("span", { class: `badge ${s.status === "review" ? "medium" : "ok"}` },
            { auto: "Automatic", confirmed: "Confirmed by reviewer", review: "Needs review" }[s.status] || s.status)),
          h("td", { class: "num" }, `${Math.round(s.confidence * 100)}%`),
          h("td", {}, s.reason, evidenceBlock(s.evidence, "Evidence")))))))));

  return h("article", { class: "report", "aria-label": `Report for ${p.address}` },
    head,
    h("div", { class: `verdict ${tone}`, role: "status" }, h("span", { class: "dot", "aria-hidden": "true" }), h("span", {}, text)),
    facts, flags, ownership, title, loans, sources,
    h("p", { class: "coverage" },
      "Coverage: DORIS, DLRC, CERSAI and MCA21 only. Court cases, tax dues, unregistered or informal loans, and loans closed before CERSAI began in 2011 are not checked. ",
      `Generated ${new Date().toLocaleString("en-IN")}.`),
    freshnessLine(p.freshness));
}

function freshnessLine(fresh) {
  if (!fresh) return null;
  const parts = Object.entries(fresh).map(([src, f]) =>
    `${src}: ${f.last_success_at ? "synced " + fmtWhen(f.last_success_at) : "never synced"}`
    + (f.status !== "ok" && f.status !== "never_synced" ? ` (${STATUS_LABELS[f.status] || f.status})` : ""));
  return h("p", { class: "coverage freshness" }, "Source freshness: ", parts.join(" · "), ".");
}

// ---------------------------------------------------------------- review queue
const STATUS_BADGE = {
  review: ["medium", "Needs review"], unmatched: ["high", "Unmatched"],
  confirmed: ["ok", "Confirmed"], rejected: ["", "Rejected"],
};
state.reviewFilter = "pending";

function reviewStatus(msg, isError) {
  const el = $("#review-status");
  el.textContent = msg || "";
  el.hidden = !msg;
  el.classList.toggle("is-error", !!isError);
}

async function decide(it, decision, propertyId, note, errEl) {
  errEl.hidden = true;
  try {
    const res = await post("/api/review/decision", {
      source: it.source, ref: it.ref, decision,
      property_id: propertyId || null, note: note || "",
    });
    reviewStatus(res.message + (res.pid && decision === "confirm" ? " The property report is updated." : ""));
    await loadReview();
  } catch (e) {
    errEl.textContent = e.message;
    errEl.hidden = false;
  }
}

function propLink(p) {
  return h("a", { href: `#property/${p.pid}` }, `${p.address} (${p.pid})`);
}

// Why the engine decided what it did: every signal, its score, and the algorithm version.
function evidenceBlock(ev, label = "Matching evidence") {
  if (!ev || !ev.signals) return null;
  const verdict = { supports: ["ok", "Supports"], against: ["high", "Against"], neutral: ["", "Neutral"] };
  return h("details", { class: "evidence" },
    h("summary", {}, label),
    h("p", { class: "muted" },
      `${OUTCOME_LABELS[ev.outcome] || ev.outcome} · confidence ${Math.round((ev.confidence || 0) * 100)}% (${ev.confidence_band}) · algorithm ${ev.algorithm_version}`),
    h("ul", { class: "reasons" }, (ev.reasons || []).map((r) => h("li", {}, r))),
    h("div", { class: "table-wrap" }, h("table", { class: "signals" },
      h("thead", {}, h("tr", {}, ["Signal", "Score", "Weight", "Verdict", "Detail"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, ev.signals.map((sg) => {
        const [tone, text] = verdict[sg.verdict] || ["", sg.verdict];
        return h("tr", {},
          h("td", {}, SIGNAL_LABELS[sg.name] || sg.name),
          h("td", { class: "num" }, sg.score == null ? "–" : sg.score.toFixed(2)),
          h("td", { class: "num" }, sg.weight == null ? "–" : sg.weight.toFixed(1)),
          h("td", {}, h("span", { class: `badge ${tone}` }, text)),
          h("td", {}, sg.detail));
      })))),
    ev.candidates && ev.candidates.length > 1
      ? h("p", { class: "muted" }, `Candidate properties: ${ev.candidates.join(", ")}`) : null);
}

function recordDetails(it) {
  return h("details", { class: "record" },
    h("summary", {}, `Source record from ${it.source}`),
    h("dl", { class: "kv" }, Object.entries(it.record).filter(([, v]) => v)
      .flatMap(([k, v]) => [h("dt", {}, k.replace(/_/g, " ")), h("dd", {}, v)])));
}

function pendingActions(it, official) {
  if (!it.resolvable) return h("p", { class: "muted" }, "Records of this type can't be resolved here yet.");
  const id = `${it.source}-${it.ref}`;
  const err = h("p", { class: "form-error", role: "alert", hidden: true });
  const note = h("input", { type: "text", class: "input", id: `note-${id}`, maxlength: "300",
    placeholder: "Why? (optional, saved to the audit log)", disabled: !official });
  let pick = () => null;
  let chooser = null;

  if (it.candidates.length) {
    chooser = h("fieldset", { class: "choices" },
      h("legend", {}, "Which property does this record belong to?"),
      it.candidates.map((c, i) => h("label", { class: "choice" },
        h("input", { type: "radio", name: `pick-${id}`, value: c.pid, checked: i === 0 ? true : null, disabled: !official }),
        h("span", {}, `${c.address} `, h("span", { class: "muted" }, c.pid)),
        h("a", { href: `#property/${c.pid}`, class: "choice-link" }, "View"))));
    pick = () => chooser.querySelector("input:checked")?.value || null;
  } else if (!it.suggested) {
    const input = h("input", { type: "text", class: "input", id: `pid-${id}`, placeholder: "e.g. P-000042",
      maxlength: "8", autocomplete: "off", disabled: !official });
    chooser = h("div", { class: "field" },
      h("label", { class: "label", for: `pid-${id}` }, "Link to property ID (find it with Search)"), input);
    pick = () => input.value.trim().toUpperCase() || null;
  }

  const onConfirm = () => {
    const pid = pick();
    if (!it.suggested && !pid) { err.textContent = "Choose or enter the property first."; err.hidden = false; return; }
    if (pid && !/^P-\d{6}$/.test(pid)) { err.textContent = "Property ID should look like P-000042."; err.hidden = false; return; }
    decide(it, "confirm", pid, note.value, err);
  };
  const confirmLabel = it.suggested ? `Confirm link to ${it.suggested.pid}` : "Link to this property";
  const rejectLabel = it.suggested || it.candidates.length ? "Reject" : "No matching property";

  return h("div", { class: "card-actions" },
    chooser,
    h("label", { class: "label", for: `note-${id}` }, "Note"), note,
    h("div", { class: "btn-row" },
      h("button", { class: "btn btn-primary", type: "button", disabled: !official, onclick: onConfirm }, confirmLabel),
      h("button", { class: "btn", type: "button", disabled: !official,
        onclick: () => decide(it, "reject", null, note.value, err) }, rejectLabel)),
    err);
}

function resolvedActions(it, official) {
  const err = h("p", { class: "form-error", role: "alert", hidden: true });
  const d = it.decision || {};
  return h("div", { class: "card-actions" },
    it.status === "confirmed" && it.linked ? h("p", {}, "Linked to ", propLink(it.linked)) : null,
    it.status === "rejected"
      ? h("p", {}, it.rejected_suggestion ? ["Rejected the suggested link to ", propLink(it.rejected_suggestion)] : "Marked as having no matching property.")
      : null,
    h("p", { class: "muted" },
      `Decided ${d.time ? new Date(d.time).toLocaleString("en-IN") : ""} by ${d.by || "a reviewer"} (${(state.meta?.roles || {})[d.role] || d.role || "reviewer"}).`,
      d.note ? ` Note: “${d.note}”` : ""),
    h("div", { class: "btn-row" },
      h("button", { class: "btn", type: "button", disabled: !official,
        onclick: () => decide(it, "reopen", null, "", err) }, "Undo decision")),
    err);
}

async function loadReview() {
  const box = $("#review-list");
  if (!box.childElementCount) box.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  try {
    const { items } = await api("/api/review");
    const pending = items.filter((i) => i.pending);
    const resolved = items.filter((i) => !i.pending);
    updateReviewCount(pending.length);
    const official = !!state.me?.can.decide;
    const shown = state.reviewFilter === "pending" ? pending : resolved;

    const seg = (key, label, n) => h("button", {
      type: "button", class: "seg", "aria-pressed": String(state.reviewFilter === key),
      onclick: () => { state.reviewFilter = key; reviewStatus(null); loadReview(); },
    }, `${label} (${n})`);

    const toolbar = h("div", { class: "review-toolbar" },
      h("div", { class: "segmented", role: "group", "aria-label": "Filter" },
        seg("pending", "Pending", pending.length), seg("resolved", "Resolved", resolved.length)),
      official
        ? h("span", { class: "badge ok" }, "You can resolve items")
        : h("p", { class: "role-note" }, "View only. Only a government official can resolve items."));

    const cards = shown.length
      ? h("div", { class: "cards" }, shown.map((it) => {
          const [tone, label] = STATUS_BADGE[it.status] || ["", it.status];
          return h("article", { class: "card", "aria-label": `${it.source} ${it.ref}` },
            h("div", { class: "card-top" },
              h("span", { class: "card-title" }, `${it.source} · ${it.ref}`),
              h("span", { class: `badge ${tone}` }, label)),
            h("p", { class: "reason" }, it.pending ? it.reason : `Engine said: ${it.original_reason || it.reason}`),
            it.pending && it.suggested ? h("p", {}, "Suggested property: ", propLink(it.suggested)) : null,
            evidenceBlock(it.evidence, `Why (confidence ${Math.round((it.evidence?.confidence ?? it.confidence) * 100)}%, algorithm ${it.algorithm_version || "?"})`),
            recordDetails(it),
            it.pending ? pendingActions(it, official) : resolvedActions(it, official));
        }))
      : h("div", { class: "empty" }, state.reviewFilter === "pending" ? "Nothing waiting for review." : "No decisions yet.");

    box.replaceChildren(toolbar, cards);
  } catch (e) {
    box.replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}
function updateReviewCount(n) {
  const el = $("#review-count");
  el.textContent = n;
  el.hidden = !n;
}

// ---------------------------------------------------------------- audit log
async function loadAudit() {
  const box = $("#audit-list");
  box.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  const filters = {};
  for (const [k, id] of [["action", "#af-action"], ["user", "#af-user"], ["purpose", "#af-purpose"]]) {
    const v = $(id).value.trim();
    if (v) filters[k] = v;
  }
  try {
    const { entries, roles, purposes } = await api("/api/audit", filters);
    if (!entries.length) { box.replaceChildren(h("div", { class: "empty" }, "Nothing logged yet.")); return; }
    box.replaceChildren(h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Time", "User", "Organisation", "Role", "Purpose", "Action", "Query / property", "Outcome"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, entries.map((e) => h("tr", { class: e.redacted ? "is-redacted" : null },
        h("td", { class: "num" }, new Date(e.time).toLocaleString("en-IN")),
        h("td", {}, e.user || "–"),
        h("td", {}, e.organisation || "–"),
        h("td", {}, roles[e.role] || e.role || "–"),
        h("td", {}, purposes[e.purpose] || e.purpose,
          e.details && e.details.reference ? h("div", { class: "muted" }, `Ref: ${e.details.reference}`) : null),
        h("td", {}, AUDIT_ACTIONS[e.action] || e.action,
          e.details && e.details.code ? h("div", { class: "muted" }, e.details.code.replaceAll("_", " ")) : null),
        h("td", {}, e.query, e.redacted ? h("div", { class: "muted" }, "Personal content removed by retention or erasure") : null),
        h("td", {}, e.outcome)))))));
  } catch (e) {
    box.replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}


// ---------------------------------------------------------------- data sources (admin)
function sourcesStatus(msg, isError) {
  const el = $("#sources-status");
  el.textContent = msg || "";
  el.hidden = !msg;
  el.classList.toggle("is-error", !!isError);
}

function statusBadge(status) {
  return h("span", { class: `badge ${STATUS_TONE[status] ?? ""}` }, STATUS_LABELS[status] || status);
}

async function queueSync(src, force) {
  try {
    const res = await post(`/api/admin/sources/${encodeURIComponent(src.source)}/sync`, { force });
    sourcesStatus(res.message);
  } catch (e) { sourcesStatus(e.message, true); }
  loadSources();
}

async function acceptSchema(src) {
  try {
    const res = await post(`/api/admin/sources/${encodeURIComponent(src.source)}/accept-schema`);
    sourcesStatus(res.message);
  } catch (e) { sourcesStatus(e.message, true); }
  loadSources();
}

async function showRejections(src, box) {
  try {
    const data = await api(`/api/admin/sources/${encodeURIComponent(src.source)}/runs/${src.last_run.run_id}/rejections`);
    box.replaceChildren(h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Row", "Record ID", "Why it was rejected"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, data.items.map((r) => h("tr", {},
        h("td", { class: "num" }, r.row_number ?? "–"), h("td", {}, r.source_ref || "–"), h("td", {}, r.reasons.join("; "))))))));
  } catch (e) { box.replaceChildren(h("p", { class: "form-error" }, e.message)); }
}

function sourceCard(src) {
  const conn = src.connector || {};
  const run = src.last_run;
  const busy = !!src.active_run;
  const kind = { csv: "CSV import", api: "Authorized API", disabled: "Disabled" }[conn.kind] || conn.kind || "–";
  const u = src.usage;
  const inr = (n) => "₹" + Number(n || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 });
  const usageBlock = u ? h("div", { class: "usage" },
    h("p", { class: "muted" }, `Authorization: ${conn.authorization_ref || "none recorded"} · `
      + (u.is_paid ? `Paid: ${inr(conn.limits?.cost_per_call_inr)} per call, ${inr(conn.limits?.cost_per_record_inr)} per record`
        + (conn.limits?.paid_usage_approved ? `, approved by ${conn.limits.approved_by} on ${conn.limits.approved_on}` : ", NOT approved")
        : "Free")),
    h("dl", { class: "facts-grid" },
      h("div", {}, h("dt", {}, `Calls (${u.period})`), h("dd", {}, `${u.calls} / ${u.call_limit}`
        + (u.calls_pct !== null ? ` · ${u.calls_pct}%` : ""))),
      h("div", {}, h("dt", {}, "Records"), h("dd", {}, u.record_limit ? `${u.records} / ${u.record_limit}` : `${u.records}`)),
      h("div", {}, h("dt", {}, "Estimated cost"), h("dd", {}, u.budget_inr ? `${inr(u.estimated_cost_inr)} / ${inr(u.budget_inr)}`
        : inr(u.estimated_cost_inr))),
      h("div", {}, h("dt", {}, "Refused calls"), h("dd", {}, `${u.blocked_calls} blocked · ${u.failed_calls} failed`))),
    u.alerts.length ? h("p", { class: "form-error" }, "Usage warning: " + u.alerts.join("; ") + ".") : null) : null;
  const pending = src.pending_schema;
  const rejBox = h("div");
  return h("article", { class: "card source-card", "aria-label": `${src.source} source` },
    h("div", { class: "card-top" },
      h("div", {}, h("h2", { class: "source-title" }, src.title), h("p", { class: "muted" }, `${src.source} · ${kind}`
        + (src.feeds ? "" : " · stored only, not used for matching"))),
      h("div", { class: "badges" }, statusBadge(busy ? src.active_run.status : src.status))),
    h("dl", { class: "facts-grid" },
      h("div", {}, h("dt", {}, "Last successful sync"), h("dd", {}, fmtWhen(src.last_success_at))),
      h("div", {}, h("dt", {}, "Last attempt"), h("dd", {}, fmtWhen(src.last_attempt_at))),
      h("div", {}, h("dt", {}, "Data as of"), h("dd", {}, fmtWhen(src.data_as_of))),
      h("div", {}, h("dt", {}, "Records held"), h("dd", {}, src.records.toLocaleString("en-IN")))),
    usageBlock,
    run ? h("p", { class: "run-line" }, `Last run #${run.run_id} (${run.trigger}): `, statusBadge(run.status),
      ` ${run.processed} processed · ${run.inserted} new · ${run.updated} changed · ${run.unchanged} unchanged · ${run.rejected} rejected`) : null,
    src.config_problem ? h("p", { class: "form-error" }, src.config_problem) : null,
    !src.config_problem && src.last_error ? h("p", { class: "form-error" }, src.last_error) : null,
    src.active_run && src.active_run.trigger === "retry" ? h("p", { class: "muted" },
      `Automatic retry queued for ${fmtWhen(src.active_run.next_attempt_at)}.`) : null,
    pending ? h("div", { class: "schema-alert" },
      h("p", {}, h("b", {}, "The source's fields changed, so imports are blocked. "),
        pending.missing?.length ? `Missing: ${pending.missing.join(", ")}. ` : "",
        pending.unexpected?.length ? `New: ${pending.unexpected.join(", ")}. ` : ""),
      pending.acceptable
        ? h("button", { class: "btn", type: "button", onclick: () => acceptSchema(src) }, "Accept the new fields")
        : h("p", { class: "muted" }, "Required fields are missing, so this can't be accepted. Fix the source or its field mapping.")) : null,
    h("div", { class: "btn-row" },
      h("button", { class: "btn btn-primary", type: "button", disabled: busy || !!src.config_problem || conn.kind === "disabled",
        onclick: () => queueSync(src, false) }, busy ? "Sync in progress…" : (src.status === "failed" ? "Retry sync" : "Sync now")),
      h("button", { class: "btn", type: "button", disabled: busy || !!src.config_problem || conn.kind === "disabled",
        title: "Ignore the stored cursor and re-read everything", onclick: () => queueSync(src, true) }, "Full re-read"),
      run && run.rejected ? h("button", { class: "btn", type: "button", onclick: () => showRejections(src, rejBox) },
        `Show ${run.rejected} rejected`) : null),
    rejBox,
    h("details", { class: "record" }, h("summary", {}, "Access still needed"), h("p", {}, src.permissions)));
}

const CAUSE_LABELS = {
  baseline: "First versioned record", new_record: "New record", source_changed: "Source record changed", related_record_changed: "Another record changed",
  config_activated: "Matching settings changed", review_decision: "Reviewer decision", record_removed: "Record removed",
};

function matchingPanel(m) {
  if (!m) return null;
  const a = m.active;
  const out = (x) => `${x[0] || "–"}${x[1] ? " " + x[1] : ""}`;
  return h("section", { class: "section" },
    h("h2", { class: "section-title" }, "Record matching"),
    m.version_mismatch
      ? h("p", { class: "callout high", role: "alert" },
        `Stored decisions were made by algorithm ${a.algorithm_version}; this server runs ${m.engine_version}. Re-matching is paused until an administrator activates a configuration for ${m.engine_version} (property-check matching activate).`)
      : null,
    m.file_differs
      ? h("p", { class: "callout medium" },
        "config/matching.toml differs from the settings in force. Nothing changes until it is activated; run property-check matching diff to see the effect.")
      : null,
    m.file_error ? h("p", { class: "callout high" }, `config/matching.toml has a problem: ${m.file_error}`) : null,
    a ? h("dl", { class: "kv" },
      h("dt", {}, "Settings in force"), h("dd", {}, `#${a.id} (${a.config_hash}), algorithm ${a.algorithm_version}`),
      h("dt", {}, "Activated"), h("dd", {}, `${fmtWhen(a.activated_at)} by ${a.activated_by}: ${a.note}`),
      ...Object.entries(a.thresholds).flatMap(([k, v]) => [h("dt", {}, k.replace(/_/g, " ")), h("dd", {}, String(v))]),
      h("dt", {}, "Decisions by algorithm"),
      h("dd", {}, Object.entries(m.decisions_by_version).map(([v, n]) => `${v || "unversioned"}: ${n}`).join(", ") || "–"),
      h("dt", {}, "Logged changes"),
      h("dd", {}, Object.entries(m.history_by_cause).map(([c, n]) => `${CAUSE_LABELS[c] || c}: ${n}`).join(", ") || "none"))
      : h("p", { class: "muted" }, "No settings activated yet; the first rebuild activates config/matching.toml."),
    m.recent_changes.length ? h("details", {},
      h("summary", {}, `Latest decision changes (${m.recent_changes.length})`),
      h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["When", "Record", "Cause", "Before", "After", "Algorithm"].map((c) => h("th", { scope: "col" }, c)))),
        h("tbody", {}, m.recent_changes.map((c) => h("tr", {},
          h("td", { class: "num" }, fmtWhen(c.at)), h("td", {}, h("span", { class: "ref" }, `${c.source} ${c.ref}`)),
          h("td", {}, CAUSE_LABELS[c.cause] || c.cause), h("td", {}, out(c.from)), h("td", {}, out(c.to)),
          h("td", {}, `${c.algorithm_version} / #${c.config_id}`))))))) : null);
}

async function loadSources() {
  clearTimeout(state.sourcesTimer);
  const box = $("#sources-list");
  if (!box.childElementCount) box.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  try {
    const data = await api("/api/admin/sources");
    const runs = data.recent_runs;
    const procRows = (data.processing || []).map((pr) => h("tr", {},
      h("td", {}, { transliteration: "Transliteration", ocr: "OCR (scanned deeds)", document_text: "PDF text" }[pr.kind] || pr.kind),
      h("td", {}, pr.provider), h("td", {}, pr.data_leaves_server ? h("span", { class: "badge high" }, "External")
        : h("span", { class: "badge ok" }, "On this server")),
      h("td", {}, pr.licence || "–"), h("td", {}, pr.cost || "–"),
      h("td", {}, h("span", { class: `badge ${pr.available ? "ok" : "medium"}` }, pr.available ? "Ready" : "Unavailable"),
        pr.available ? null : h("span", { class: "muted" }, " " + pr.status))));
    box.replaceChildren(
      h("div", { class: "cards" }, data.sources.map(sourceCard)),
      matchingPanel(data.matching),
      h("h2", { class: "section-title" }, "Document and text processing"),
      h("p", { class: "muted" }, "Open-source tools running on this server. Personal data and deeds are never sent to an external service without an approved privacy review."),
      h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Task", "Provider", "Where it runs", "Licence", "Cost", "Status"].map((c) => h("th", { scope: "col" }, c)))),
        h("tbody", {}, procRows))),
      h("h2", { class: "section-title" }, "Recent syncs"),
      runs.length ? h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["#", "Source", "Trigger", "Status", "Processed", "New", "Changed", "Rejected", "Finished"].map((c) => h("th", { scope: "col" }, c)))),
        h("tbody", {}, runs.map((r) => h("tr", {},
          h("td", { class: "num" }, r.run_id), h("td", {}, r.source), h("td", {}, r.trigger + (r.attempt > 1 ? ` (try ${r.attempt})` : "")),
          h("td", {}, statusBadge(r.status)), h("td", { class: "num" }, r.processed), h("td", { class: "num" }, r.inserted),
          h("td", { class: "num" }, r.updated), h("td", { class: "num" }, r.rejected), h("td", { class: "num" }, fmtWhen(r.finished_at)))))))
        : h("div", { class: "empty" }, "No syncs yet."));
    if (data.sources.some((x) => x.active_run && x.active_run.status === "running" || (x.active_run && new Date(x.active_run.next_attempt_at) <= new Date()))) {
      state.sourcesTimer = setTimeout(loadSources, 3000);  // refresh while work is in progress
    }
  } catch (e) {
    box.replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}

// ---------------------------------------------------------------- boot
function updateHint() {
  const t = guessType($("#q").value);
  $("#q-hint").replaceChildren(t ? h("span", {}, "Searching by: ", h("b", {}, INPUT_TYPES[t])) : "\u00a0");
}

async function afterSignIn() {
  showUser();
  if (state.me.session && state.me.session.restricted) { $("#tabs").hidden = false; return route(); }
  state.meta = await api("/api/meta");
  const { purposes, examples, stats } = state.meta;
  const purpose = $("#purpose");
  purpose.replaceChildren(h("option", { value: "" }, "Choose a purpose"),
    ...Object.entries(purposes).map(([k, v]) => h("option", { value: k }, v)));
  const saved = store.get("purpose") || "";
  purpose.value = purposes[saved] ? saved : "";
  updatePurpose();
  document.querySelector('label[for="q"]').textContent = state.meta.name_search_allowed
    ? "Address, owner, khasra, registration number or CIN" : "Address, khasra, registration number or CIN";
  $("#q").placeholder = state.meta.name_search_allowed ? "e.g. B-214 Dwarka Sector 12, or an owner's name"
    : "e.g. B-214 Dwarka Sector 12 or Bawana 45//12";
  $("#examples-wrap").hidden = !examples.length;
  $("#examples").replaceChildren(...examples.map((ex) =>
    h("button", { class: "chip", type: "button", onclick: () => { $("#q").value = ex.query; updateHint(); runSearch(ex.query); } }, ex.query)));
  if (stats.pending_review !== null) updateReviewCount(stats.pending_review);
  route();
}

async function init() {
  $("#purpose").addEventListener("change", (e) => { store.set("purpose", e.target.value); updatePurpose(); showFormError(null); });
  $("#audit-filter").addEventListener("submit", (e) => { e.preventDefault(); loadAudit(); });
  $("#q").addEventListener("input", () => { updateHint(); showFormError(null); });
  $("#search-form").addEventListener("submit", (e) => { e.preventDefault(); runSearch($("#q").value); });
  window.addEventListener("hashchange", route);

  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const email = $("#email").value.trim(), password = $("#password").value;
    const err = $("#login-error");
    if (!email || !password) { err.textContent = "Enter your email and password."; err.hidden = false; return; }
    const btn = $("#login-btn");
    btn.disabled = true;
    try {
      const res = await fetch("/api/auth/login", { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password }) });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(errorMessage(body, res.status));
      $("#password").value = "";
      if (body.mfa_required) { showMfa(); return; }
      state.me = body;
      await afterSignIn();
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
    } finally {
      btn.disabled = false;
    }
  });

  $("#mfa-form").addEventListener("submit", submitMfa);
  loadSsoOptions();

  $("#logout").addEventListener("click", async () => {
    try { await post("/api/auth/logout"); } catch { /* the session may already be gone */ }
    state.me = null;
    state.lastSearch = null;
    $("#results").replaceChildren();
    location.hash = "#search";
    showLogin("You've signed out.");
  });

  try {
    state.me = await api("/api/me");
    await afterSignIn();
  } catch (e) {
    if (e instanceof AuthError) showLogin();
    else showLogin(`Could not reach the server: ${e.message}`);
  }
}

document.addEventListener("DOMContentLoaded", init);
