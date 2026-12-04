"use strict";
// Privacy pages: "Your privacy" for every user and "Privacy administration" for administrators.
// Uses h(), $(), api(), post(), fmtWhen-style helpers and state from app.js.

const KIND_LABELS = { access: "Access to my data", correction: "Correction", erasure: "Erasure", grievance: "Grievance" };
const REQ_STATUS = {
  submitted: "Submitted", in_progress: "In progress", awaiting_requester: "Waiting for you",
  resolved: "Resolved", rejected: "Rejected", withdrawn: "Withdrawn",
};
const REQ_TONE = { submitted: "info", in_progress: "info", awaiting_requester: "medium", resolved: "ok", rejected: "high", withdrawn: "" };
const OUTCOME_TEXT = {
  data_provided: "Data provided", not_found: "No data found", corrected_account: "Account corrected",
  referred_to_source: "Referred to the source department", no_change: "No change needed",
  account_erased: "Account erased", not_applicable_official_record: "Not applicable: official record",
  refused_legal_obligation: "Refused: legal obligation to keep", addressed: "Addressed", not_upheld: "Not upheld",
};
const ACTION_TEXT = {
  retain: "Keep (review only)", redact: "Redact personal content", archive_redact: "Archive, then redact",
  delete: "Delete", archive_delete: "Archive, then delete",
};
const CLASS_TONE = { personal: "medium", personal_third_party: "high", restricted: "info", internal: "" };
const INC_STATUSES = ["open", "investigating", "contained", "resolved", "closed"];
const PADMIN_TABS = [["overview", "Overview"], ["requests", "Requests"], ["retention", "Retention and holds"],
  ["policy", "Policy"], ["incidents", "Incidents"], ["access", "Access review"], ["orgs", "Organisations"]];
const ROLE_NAMES = { citizen: "Citizen", bank: "Bank", official: "Official", admin: "Admin" };

const when = (iso) => (iso ? new Date(iso).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" }) : "–");
const day = (iso) => (iso ? new Date(iso).toLocaleDateString("en-IN", { dateStyle: "medium" }) : "–");
const badge = (text, tone) => h("span", { class: `badge ${tone || ""}` }, text);

function statusLine(sel, msg, isError) {
  const el = $(sel);
  el.textContent = msg || "";
  el.hidden = !msg;
  el.classList.toggle("is-error", !!isError);
  if (msg) el.scrollIntoView({ block: "nearest" });
}
const pStatus = (m, e) => statusLine("#privacy-status", m, e);
const aStatus = (m, e) => statusLine("#padmin-status", m, e);

function field(label, control, hint) {
  const id = control.id || `f-${Math.random().toString(36).slice(2, 9)}`;
  control.id = id;
  return h("div", { class: "field" }, h("label", { for: id, class: "label" }, label), control,
    hint ? h("p", { class: "hint" }, hint) : null);
}
const input = (props) => h("input", { class: "input", ...props });
const textarea = (props) => h("textarea", { class: "input", rows: 4, ...props });
function select(options, props) {
  return h("select", { class: "input", ...props }, options.map(([v, t]) => h("option", { value: v }, t)));
}
function table(head, rows) {
  return h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, head.map((c) => h("th", { scope: "col" }, c)))),
    h("tbody", {}, rows)));
}
function card(title, ...kids) {
  return h("section", { class: "panel" }, title ? h("h2", {}, title) : null, ...kids);
}
async function guarded(fn, status) {
  try { await fn(); } catch (e) { status(e.message, true); }
}
function events(list) {
  return h("ol", { class: "timeline" }, list.map((e) => h("li", { class: e.internal ? "is-internal" : null },
    h("div", { class: "tl-head" }, h("b", {}, e.kind.replaceAll("_", " ")),
      e.to ? ` → ${REQ_STATUS[e.to] || e.to}` : "", h("span", { class: "muted" }, ` · ${when(e.at)} · ${e.by_role || ""}`),
      e.internal ? badge("internal", "") : null),
    e.note ? h("p", {}, e.note) : null)));
}
function readFileB64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",", 2)[1] || "");
    r.onerror = () => reject(new Error("Could not read the file."));
    r.readAsDataURL(file);
  });
}
function docList(req) {
  if (!req.documents.length) return h("p", { class: "muted" }, "No documents.");
  return h("ul", { class: "plain" }, req.documents.map((d) => h("li", {},
    h("a", { href: `/api/privacy/requests/${req.ref}/documents/${d.id}` }, d.filename),
    h("span", { class: "muted" }, ` · ${(d.size / 1024).toFixed(0)} KB · ${day(d.uploaded_at)}`))));
}
function uploadForm(req, after, status) {
  const file = h("input", { type: "file", accept: "application/pdf,image/png,image/jpeg" });
  return h("form", { class: "inline-form", onsubmit: (ev) => { ev.preventDefault(); guarded(async () => {
    const f = file.files[0];
    if (!f) throw new Error("Choose a PDF, PNG or JPEG file.");
    if (f.size > 5 * 1024 * 1024) throw new Error("Files must be 5 MB or smaller.");
    await post(`/api/privacy/requests/${req.ref}/documents`, { filename: f.name, content_base64: await readFileB64(f) });
    status(`Uploaded ${f.name}.`);
    after();
  }, status); } }, field("Add a supporting document (PDF, PNG or JPEG, up to 5 MB)", file),
  h("button", { class: "btn btn-small", type: "submit" }, "Upload"));
}

// ================================================================ "Your privacy" (every user)
async function loadPrivacy(arg) {
  pStatus(state.flash || null);
  state.flash = null;
  const box = $("#privacy-body");
  box.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  if (arg && /^PR-\d{6}$/.test(arg)) return showMyRequest(arg);
  await guarded(async () => {
    const [notice, mine] = await Promise.all([api("/api/privacy/notice"), api("/api/privacy/requests")]);
    const dataBox = h("div");
    box.replaceChildren(
      card("What we keep, and for how long",
        h("p", { class: "muted" }, `Privacy notice version ${notice.version}. ${notice.grievance_contact || ""}`),
        table(["Data", "After the period", "Period"], notice.retention.map((r) => h("tr", {},
          h("td", {}, r.label), h("td", {}, r.action_label), h("td", { class: "num" }, r.days ? `${r.days} days` : "–")))),
        h("details", {}, h("summary", {}, "Read the full notice"),
          ...notice.text.split(/\n\s*\n/).map((p) => h("p", {}, p.trim())))),
      card("Your data",
        h("p", {}, "See your account, the searches you made, the reports you opened and your sign-ins. Viewing it is logged."),
        h("button", { class: "btn", type: "button", onclick: () => showMyData(dataBox) }, "Show my data"), dataBox),
      card("Your requests",
        mine.items.length ? table(["Reference", "Type", "Subject", "Status", "Respond by"], mine.items.map((r) => h("tr", {},
          h("td", {}, h("a", { href: `#privacy/${r.ref}` }, r.ref)), h("td", {}, KIND_LABELS[r.kind]), h("td", {}, r.subject),
          h("td", {}, badge(REQ_STATUS[r.status], REQ_TONE[r.status])),
          h("td", {}, day(r.due_at), r.overdue ? badge("overdue", "high") : null))))
          : h("p", { class: "muted" }, "You haven't made any requests."),
        newRequestForm(notice.response_days)));
  }, pStatus);
}

async function showMyData(box) {
  await guarded(async () => {
    const d = await api("/api/privacy/my-data");
    const rows = (list) => list.length ? table(["Time", "Action", "Purpose", "What", "Reference"], list.map((a) => h("tr", {},
      h("td", { class: "num" }, when(a.time)), h("td", {}, AUDIT_ACTIONS[a.action] || a.action), h("td", {}, a.purpose),
      h("td", {}, a.redacted ? h("i", { class: "muted" }, "removed after retention period") : a.query), h("td", {}, a.reference || "–"))))
      : h("p", { class: "muted" }, "None.");
    box.replaceChildren(
      h("dl", { class: "kv" }, h("dt", {}, "Name"), h("dd", {}, d.account.name), h("dt", {}, "Email"), h("dd", {}, d.account.email),
        h("dt", {}, "Role"), h("dd", {}, d.account.role), h("dt", {}, "Organisation"), h("dd", {}, d.account.organisation || "–"),
        h("dt", {}, "Account created"), h("dd", {}, when(d.account.created_at)),
        h("dt", {}, "Notices acknowledged"), h("dd", {}, d.notice_acknowledgements.map((n) => `${n.version} (${day(n.at)})`).join(", ") || "–")),
      h("h3", {}, `Searches (${d.searches.length})`), rows(d.searches),
      h("h3", {}, `Reports opened (${d.report_views.length})`), rows(d.report_views),
      h("h3", {}, `Sign-ins (${d.sign_ins.length})`), rows(d.sign_ins),
      h("p", { class: "muted" }, d.note));
  }, pStatus);
}

function newRequestForm(days) {
  const kind = select(Object.entries(KIND_LABELS), { required: true });
  const subject = input({ maxlength: 200, required: true });
  const desc = textarea({ maxlength: 4000, required: true });
  const source = select([["", "Not about a registry record"], ["DORIS", "DORIS deed"], ["DLRC", "DLRC land record"],
    ["CERSAI", "CERSAI charge"], ["MCA21", "MCA21 charge"]]);
  const sref = input({ maxlength: 64, placeholder: "Registration number, khasra or charge ID" });
  const pid = input({ maxlength: 9, placeholder: "P-000123", pattern: "P-\\d{6}" });
  const srcHint = h("p", { class: "hint" }, "We can't change official records. We record your request and tell you which department can correct it.");
  return h("form", { class: "stack", onsubmit: (ev) => { ev.preventDefault(); guarded(async () => {
    const body = { kind: kind.value, subject: subject.value, description: desc.value };
    if (source.value) { body.source = source.value; body.source_ref = sref.value; }
    if (pid.value.trim()) body.property_id = pid.value.trim().toUpperCase();
    const r = await post("/api/privacy/requests", body);
    state.flash = `Request ${r.ref} received. We aim to respond within ${days} days.`;
    location.hash = `#privacy/${r.ref}`;
  }, pStatus); } },
  h("h3", {}, "Make a request"),
  field("Type", kind, "Erasure removes your account and the details of your searches. It can't remove official registry records."),
  field("Subject", subject), field("Details", desc),
  field("Is it about a registry record?", source), field("Record reference", sref), srcHint,
  field("Property ID (optional)", pid),
  h("button", { class: "btn btn-primary", type: "submit" }, "Send request"));
}

async function showMyRequest(ref) {
  const box = $("#privacy-body");
  await guarded(async () => {
    const r = await api(`/api/privacy/requests/${ref}`);
    const open = !["resolved", "rejected", "withdrawn"].includes(r.status);
    const reply = textarea({ maxlength: 4000 });
    box.replaceChildren(
      h("p", {}, h("a", { href: "#privacy" }, "← All your requests")),
      card(`${r.ref}: ${r.subject}`,
        h("p", {}, badge(REQ_STATUS[r.status], REQ_TONE[r.status]), " ", KIND_LABELS[r.kind],
          h("span", { class: "muted" }, ` · opened ${day(r.created_at)} · respond by ${day(r.due_at)}`),
          r.overdue ? badge("overdue", "high") : null),
        h("p", {}, r.description),
        r.referral ? h("p", { class: "callout" }, `About an official ${r.source} record (${r.source_ref}). Corrections are made by ${r.referral}.`) : null,
        r.outcome_code ? h("p", { class: "callout" }, h("b", {}, OUTCOME_TEXT[r.outcome_code] || r.outcome_code), r.resolution ? `: ${r.resolution}` : "") : null,
        h("h3", {}, "History"), events(r.events),
        h("h3", {}, "Documents"), docList(r),
        open ? uploadForm(r, () => showMyRequest(ref), pStatus) : null,
        open ? h("form", { class: "stack", onsubmit: (ev) => { ev.preventDefault(); guarded(async () => {
          await post(`/api/privacy/requests/${ref}/reply`, { note: reply.value });
          pStatus("Message sent."); showMyRequest(ref);
        }, pStatus); } }, field("Add a message", reply), h("button", { class: "btn", type: "submit" }, "Send")) : null,
        open ? h("button", { class: "btn btn-danger", type: "button", onclick: () => guarded(async () => {
          if (!confirm("Withdraw this request?")) return;
          await post(`/api/privacy/requests/${ref}/withdraw`);
          pStatus("Request withdrawn."); showMyRequest(ref);
        }, pStatus) }, "Withdraw request") : null));
  }, pStatus);
}

// ================================================================ Privacy administration
function padminRoute() {
  const parts = location.hash.replace(/^#/, "").split("/");
  return { tab: PADMIN_TABS.some(([k]) => k === parts[1]) ? parts[1] : "overview", arg: parts[2] };
}

async function loadPrivacyAdmin() {
  const { tab, arg } = padminRoute();
  aStatus(null);
  $("#padmin-tabs").replaceChildren(...PADMIN_TABS.map(([k, label]) =>
    h("a", { href: `#padmin/${k}`, "aria-current": k === tab ? "page" : null }, label)));
  $("#padmin-body").replaceChildren(h("div", { class: "loading" }, "Loading…"));
  const fn = { overview: paOverview, requests: arg ? paRequest : paRequests, retention: paRetention, policy: paPolicy,
    incidents: paIncidents, access: paAccess, orgs: paOrgs }[tab];
  await guarded(() => fn(arg), aStatus);
}
const body = (...kids) => $("#padmin-body").replaceChildren(...kids.filter((k) => k !== null && k !== undefined && k !== false));

async function paOverview() {
  const o = await api("/api/admin/privacy/overview");
  const c = o.cases;
  body(
    h("div", { class: "stat-row" },
      stat("Open requests", c.requests_open, c.requests_overdue ? `${c.requests_overdue} overdue` : null, "#padmin/requests"),
      stat("Open incidents", c.incidents_open, null, "#padmin/incidents"),
      stat("Active legal holds", c.holds_active, null, "#padmin/retention"),
      stat("Policy version", o.policy.version, o.policy.file_differs ? "file differs" : null, "#padmin/policy")),
    o.policy.file_differs ? h("p", { class: "callout" }, "config/privacy.toml differs from the policy in force. Nothing changes until an administrator activates a new version.") : null,
    !o.archive_key_configured ? h("p", { class: "callout" }, "No archive key is configured (PC_ARCHIVE_KEY), so archive-then-redact rules can't run.") : null,
    card("Data inventory",
      h("p", { class: "muted" }, "Every category of data the platform holds, how it is classified, where it lives and what retention may ever do to it."),
      table(["Category", "Classification", "Stored in", "Records", "Retention", "Note"], o.inventory.map((x) => h("tr", {},
        h("td", {}, h("b", {}, x.label), h("div", { class: "muted" }, x.description)),
        h("td", {}, badge(x.classification.replaceAll("_", " "), CLASS_TONE[x.classification]), h("div", { class: "muted" }, x.classification_label)),
        h("td", {}, h("code", {}, x.store)),
        h("td", { class: "num" }, x.records.toLocaleString("en-IN"), x.redacted ? h("div", { class: "muted" }, `${x.redacted} redacted`) : null),
        h("td", {}, x.retention ? `${ACTION_TEXT[x.retention.action]}${x.retention.days ? ` after ${x.retention.days} days` : ""}` : "Keep"),
        h("td", { class: "muted" }, x.legal_note || "–"))))),
    card("Record of processing activities",
      table(["Activity", "Purpose", "People", "Data", "Legal basis", "Recipients", "Processors", "Cross-border"], o.activities.map((a) => h("tr", {},
        h("td", {}, h("b", {}, a.name)), h("td", {}, a.purpose), h("td", {}, a.data_principals.join(", ")),
        h("td", {}, a.data_categories.join(", ")), h("td", {}, a.legal_basis), h("td", {}, a.recipients.join(", ")),
        h("td", {}, a.processors.join(", ")), h("td", {}, a.cross_border))))));
}
function stat(label, value, note, href) {
  return h("a", { class: "stat", href }, h("span", { class: "stat-num" }, String(value)), h("span", {}, label),
    note ? h("span", { class: "badge medium" }, note) : null);
}

async function paRequests() {
  const filter = select([["open", "Open"], ["", "All"], ["resolved", "Resolved"], ["rejected", "Rejected"], ["withdrawn", "Withdrawn"]]);
  filter.value = store.get("pa-req-filter") ?? "open";
  const list = h("div");
  const draw = async () => {
    store.set("pa-req-filter", filter.value);
    const { items } = await api("/api/admin/privacy/requests", filter.value ? { status: filter.value } : {});
    list.replaceChildren(items.length ? table(["Reference", "Type", "Requester", "Subject", "Status", "Due"], items.map((r) => h("tr", {},
      h("td", {}, h("a", { href: `#padmin/requests/${r.ref}` }, r.ref)), h("td", {}, KIND_LABELS[r.kind]), h("td", {}, r.requester),
      h("td", {}, r.subject), h("td", {}, badge(REQ_STATUS[r.status], REQ_TONE[r.status])),
      h("td", {}, day(r.due_at), r.overdue ? badge("overdue", "high") : null)))) : h("p", { class: "empty" }, "No requests."));
  };
  filter.addEventListener("change", () => guarded(draw, aStatus));
  body(card("Privacy requests", field("Show", filter), list));
  await draw();
}

async function paRequest(ref) {
  const r = await api(`/api/privacy/requests/${ref}`);
  const open = !["resolved", "rejected", "withdrawn"].includes(r.status);
  const reload = () => guarded(() => paRequest(ref), aStatus);
  const note = textarea({ maxlength: 4000 });
  const internal = h("input", { type: "checkbox", id: "pa-internal" });
  const to = select(r.allowed_transitions.map((s) => [s, s === "awaiting_requester" ? "Waiting for requester" : REQ_STATUS[s]]));
  const outcome = select([["", "Choose an outcome"], ...r.allowed_outcomes.filter((o) => !["account_erased", "corrected_account"].includes(o)).map((o) => [o, OUTCOME_TEXT[o]])]);
  const snote = textarea({ maxlength: 4000 });
  const actions = [];
  if (open && r.kind === "erasure") {
    const enote = textarea({ maxlength: 4000 });
    actions.push(card("Erase the requester's account",
      h("p", {}, "Deactivates and pseudonymises the account, signs it out and removes the personal content of its searches, report views and sign-ins. The audit trail of who did what and when stays. Official registry records are not touched. This can't be undone."),
      r.legal_hold ? h("p", { class: "callout" }, "A legal hold applies to this user: erasure will be refused.") : null,
      field("Why (identity checked, how)", enote),
      h("button", { class: "btn btn-danger", type: "button", onclick: () => guarded(async () => {
        if (!confirm(`Erase the account of ${r.requester.email}? This can't be undone.`)) return;
        const out = await post(`/api/admin/privacy/requests/${ref}/erase`, { note: enote.value });
        aStatus(`Account erased; ${out.redacted} activity records redacted.`); reload();
      }, aStatus) }, "Erase account")));
  }
  if (open && r.kind === "correction" && !r.source) {
    const nm = input({ maxlength: 120, value: r.requester.name });
    const cn = textarea({ maxlength: 4000 });
    actions.push(card("Correct the account name", field("Correct name", nm), field("Note", cn),
      h("button", { class: "btn", type: "button", onclick: () => guarded(async () => {
        await post(`/api/admin/privacy/requests/${ref}/correct-name`, { display_name: nm.value, note: cn.value });
        aStatus("Name corrected and request resolved."); reload();
      }, aStatus) }, "Correct and resolve")));
  }
  body(
    h("p", {}, h("a", { href: "#padmin/requests" }, "← All requests")),
    card(`${r.ref}: ${r.subject}`,
      h("p", {}, badge(REQ_STATUS[r.status], REQ_TONE[r.status]), " ", KIND_LABELS[r.kind],
        h("span", { class: "muted" }, ` · opened ${day(r.created_at)} · due ${day(r.due_at)}`), r.overdue ? badge("overdue", "high") : null,
        r.legal_hold ? badge("legal hold", "medium") : null),
      h("dl", { class: "kv" }, h("dt", {}, "Requester"), h("dd", {}, `${r.requester.name} <${r.requester.email}> · ${ROLE_NAMES[r.requester.role] || r.requester.role}`),
        h("dt", {}, "Organisation"), h("dd", {}, r.requester.organisation || "–"),
        h("dt", {}, "Assigned to"), h("dd", {}, r.assigned_to || "–"),
        r.source ? h("dt", {}, "Registry record") : null, r.source ? h("dd", {}, `${r.source} ${r.source_ref} → ${r.referral}`) : null,
        r.property_id ? h("dt", {}, "Property") : null, r.property_id ? h("dd", {}, r.property_id) : null),
      h("p", {}, r.description),
      open ? h("p", { class: "muted" }, `To look up records for this request, search with purpose "Platform support" and reference ${r.ref}.`) : null,
      r.outcome_code ? h("p", { class: "callout" }, h("b", {}, OUTCOME_TEXT[r.outcome_code] || r.outcome_code), r.resolution ? `: ${r.resolution}` : "") : null,
      h("h3", {}, "History"), events(r.events), h("h3", {}, "Documents"), docList(r),
      open ? uploadForm(r, reload, aStatus) : null),
    ...actions,
    card("Add a note", field("Note", note), h("label", { class: "check" }, internal, " Internal (not shown to the requester)"),
      h("button", { class: "btn", type: "button", onclick: () => guarded(async () => {
        await post(`/api/admin/privacy/requests/${ref}/note`, { note: note.value, internal: internal.checked });
        aStatus("Note added."); reload();
      }, aStatus) }, "Add note")),
    r.allowed_transitions.length ? card("Change status", field("New status", to), field("Outcome (to resolve or reject)", outcome),
      field("Note to the requester (required to resolve, reject or ask for information)", snote),
      h("button", { class: "btn btn-primary", type: "button", onclick: () => guarded(async () => {
        await post(`/api/admin/privacy/requests/${ref}/status`, { status: to.value, note: snote.value, outcome_code: outcome.value });
        aStatus("Status changed."); reload();
      }, aStatus) }, "Update")) : null);
}

async function paRetention() {
  const [{ runs }, { holds }, pol] = await Promise.all([api("/api/admin/privacy/retention/runs"), api("/api/admin/privacy/holds"),
    api("/api/admin/privacy/policy")]);
  const out = h("div");
  const note = input({ maxlength: 1000, placeholder: "e.g. Scheduled monthly run" });
  const confirmBox = h("input", { type: "checkbox", id: "ret-confirm" });
  const showRun = (run) => out.replaceChildren(h("h3", {}, `${run.mode === "execute" ? "Run" : "Preview"} ${run.id} (policy v${run.policy_version})`),
    table(["Category", "Rule", "Eligible now", "Changed", "Held back", "Due for legal review"], Object.values(run.results).map((x) => h("tr", {},
      h("td", {}, x.label), h("td", {}, `${ACTION_TEXT[x.action]}${x.days ? ` after ${x.days} days` : ""}`),
      h("td", { class: "num" }, x.eligible), h("td", { class: "num" }, x.done ?? "–"), h("td", { class: "num" }, x.held_back),
      h("td", { class: "num" }, x.review_due || "–")))));
  const hEmail = input({ type: "email", maxlength: 254, placeholder: "user@example.test" });
  const hCat = select([["", "or a whole category…"], ...Object.entries(pol.categories).map(([k, c]) => [k, c.label])]);
  const hReason = textarea({ maxlength: 2000 });
  body(
    card("Retention",
      h("p", {}, "Preview shows what the rules would do now. Running them removes personal content from old search, report and sign-in records (the record that the event happened stays) and deletes documents of long-closed requests. Official records, review decisions, requests and the administrative audit trail are never changed."),
      h("button", { class: "btn", type: "button", onclick: () => guarded(async () => showRun(await post("/api/admin/privacy/retention/preview")), aStatus) }, "Preview"),
      out,
      h("form", { class: "stack", onsubmit: (ev) => { ev.preventDefault(); guarded(async () => {
        const run = await post("/api/admin/privacy/retention/run", { note: note.value, confirm: confirmBox.checked });
        showRun(run); aStatus(`Retention run ${run.id} finished.`);
      }, aStatus); } }, field("Reason for running", note),
      h("label", { class: "check" }, confirmBox, " I understand this redacts or deletes records and can't be undone"),
      h("button", { class: "btn btn-danger", type: "submit" }, "Run retention now")),
      h("h3", {}, "Previous runs"),
      runs.length ? table(["Run", "Mode", "By", "When", "Note", "Changed"], runs.map((r) => h("tr", {},
        h("td", {}, h("button", { class: "linklike", type: "button", onclick: () => showRun(r) }, String(r.id))), h("td", {}, r.mode),
        h("td", {}, r.by), h("td", {}, when(r.started_at)), h("td", {}, r.note || "–"),
        h("td", {}, Object.values(r.results).map((x) => x.done ? `${x.label}: ${x.done}` : null).filter(Boolean).join("; ") || "–")))) : h("p", { class: "muted" }, "None yet.")),
    card("Legal holds",
      h("p", {}, "A hold stops retention and erasure from touching one user's records, or a whole category, until it is released."),
      holds.length ? table(["Hold", "Scope", "Reason", "Placed", "Status"], holds.map((x) => h("tr", {},
        h("td", {}, String(x.id)), h("td", {}, x.user || x.category_label), h("td", {}, x.reason),
        h("td", {}, `${when(x.placed_at)} by ${x.placed_by}`),
        h("td", {}, x.released_at ? `Released ${day(x.released_at)}: ${x.release_note}` : h("button", { class: "btn btn-small", type: "button", onclick: () => guarded(async () => {
          const n = prompt("Why is this hold being released?");
          if (!n) return;
          await post(`/api/admin/privacy/holds/${x.id}/release`, { note: n });
          aStatus("Hold released."); paRetention();
        }, aStatus) }, "Release"))))) : h("p", { class: "muted" }, "No holds."),
      h("form", { class: "stack", onsubmit: (ev) => { ev.preventDefault(); guarded(async () => {
        const b = { reason: hReason.value };
        if (hEmail.value.trim()) b.user_email = hEmail.value.trim(); else if (hCat.value) b.category = hCat.value;
        await post("/api/admin/privacy/holds", b);
        aStatus("Hold placed."); paRetention();
      }, aStatus); } }, h("h3", {}, "Place a hold"), field("User email", hEmail), field("Category", hCat), field("Reason", hReason),
      h("button", { class: "btn", type: "submit" }, "Place hold"))));
}

async function paPolicy() {
  const p = await api("/api/admin/privacy/policy");
  const pol = structuredClone(p.active.policy);
  const roleBoxes = (list, onChange) => h("span", { class: "checks" }, p.roles.map((r) => {
    const cb = h("input", { type: "checkbox", checked: list.includes(r) || null });
    cb.addEventListener("change", () => onChange(r, cb.checked));
    return h("label", { class: "check" }, cb, ` ${ROLE_NAMES[r]}`);
  }));
  const toggle = (obj, key) => {
    const cb = h("input", { type: "checkbox", checked: obj[key] || null });
    cb.addEventListener("change", () => { obj[key] = cb.checked; });
    return cb;
  };
  const setRole = (arr) => (r, on) => { const i = arr.indexOf(r); if (on && i < 0) arr.push(r); if (!on && i >= 0) arr.splice(i, 1); };
  const purposeRows = Object.entries(pol.purposes).map(([k, x]) => h("tr", {},
    h("td", {}, h("b", {}, x.label), h("div", { class: "muted" }, k)), h("td", {}, toggle(x, "enabled")),
    h("td", {}, roleBoxes(x.roles, setRole(x.roles))), h("td", {}, (x.org_kinds || []).join(", ") || "any"),
    h("td", {}, toggle(x, "name_search")), h("td", {}, toggle(x, "requires_reference"))));
  const retentionRows = Object.entries(pol.retention).map(([k, r]) => {
    const cat = p.categories[k];
    const days = input({ type: "number", min: 0, max: 36500, value: r.days, class: "input input-num" });
    days.addEventListener("change", () => { r.days = Number(days.value); });
    const act = select(cat.allowed_actions.map((a) => [a, ACTION_TEXT[a]]));
    act.value = r.action;
    act.addEventListener("change", () => { r.action = act.value; });
    return h("tr", {}, h("td", {}, cat.label), h("td", {}, act), h("td", {}, days), h("td", { class: "muted" }, cat.legal_note || "–"));
  });
  const ns = pol.name_search;
  const limit = input({ type: "number", min: 0, max: 10000, value: ns.daily_limit, class: "input input-num" });
  limit.addEventListener("change", () => { ns.daily_limit = Number(limit.value); });
  const nv = input({ value: pol.policy.notice_version, maxlength: 40 });
  nv.addEventListener("change", () => { pol.policy.notice_version = nv.value.trim(); });
  const nt = textarea({ rows: 10, maxlength: 8000 });
  nt.value = pol.policy.notice_text;
  nt.addEventListener("change", () => { pol.policy.notice_text = nt.value; });
  const rd = input({ type: "number", min: 1, max: 365, value: pol.policy.request_response_days, class: "input input-num" });
  rd.addEventListener("change", () => { pol.policy.request_response_days = Number(rd.value); });
  const ih = input({ type: "number", min: 1, max: 720, value: pol.policy.incident_report_hours, class: "input input-num" });
  ih.addEventListener("change", () => { pol.policy.incident_report_hours = Number(ih.value); });
  const why = input({ maxlength: 1000, placeholder: "e.g. Counsel's review of 12 Dec" });
  body(
    h("p", { class: "callout" }, "Values in the shipped policy are placeholders for legal review. Saving creates a new, permanent version; the old one is kept and every change is in the audit log. Changing the notice version makes every user acknowledge the notice again."),
    card("Search purposes", table(["Purpose", "On", "Roles", "Organisation kinds", "Name search", "Reference required"], purposeRows),
      h("p", { class: "hint" }, "Administrators can only use purposes tied to an open privacy request or incident.")),
    card("Searching for people", h("p", {}, "Roles allowed to search by a person's name: ", roleBoxes(ns.roles, setRole(ns.roles))),
      field("Name searches per user per 24 hours", limit),
      h("label", { class: "check" }, toggle(ns, "require_reference"), " Require a reference for every name search")),
    card("Retention", table(["Data", "After the period", "Days", "Constraint"], retentionRows),
      h("p", { class: "hint" }, `Redaction or deletion needs at least ${p.min_redact_days} days. Actions not listed for a category are not allowed for it.`)),
    card("Notice and response times", field("Notice version", nv), field("Notice text", nt),
      field("Days to respond to a request", rd), field("Hours to report an incident to the Board", ih)),
    card("Save as a new version", field("Why is the policy changing?", why),
      h("button", { class: "btn btn-primary", type: "button", onclick: () => guarded(async () => {
        const out = await post("/api/admin/privacy/policy", { policy: pol, note: why.value });
        aStatus(out.changed ? `Policy version ${out.version} is in force. ${out.changes.join("; ")}` : out.message);
        state.meta = await api("/api/meta");
        paPolicy();
      }, aStatus) }, "Activate new version")),
    card("Versions", table(["Version", "Activated", "By", "Why", ""], p.versions.map((v) => h("tr", {},
      h("td", {}, `v${v.version}`), h("td", {}, when(v.at)), h("td", {}, v.by), h("td", {}, v.note),
      h("td", {}, v.active ? badge("in force", "ok") : ""))))));
}

async function paIncidents() {
  const { items, report_hours } = await api("/api/admin/privacy/incidents");
  const title = input({ maxlength: 200 });
  const desc = textarea({ maxlength: 8000 });
  const sev = select([["low", "Low"], ["medium", "Medium"], ["high", "High"], ["critical", "Critical"]]);
  const det = input({ type: "datetime-local" });
  const est = input({ type: "number", min: 0, class: "input input-num" });
  body(
    card("Privacy incidents",
      h("p", {}, `Track personal-data incidents from detection to closure. The Board report window is set to ${report_hours} hours (legal review).`),
      items.length ? h("div", {}, items.map(incidentCard)) : h("p", { class: "muted" }, "No incidents recorded.")),
    card("Record an incident", field("Title", title), field("What happened", desc), field("Severity", sev),
      field("Detected at (your local time)", det), field("People affected (estimate)", est),
      h("button", { class: "btn btn-primary", type: "button", onclick: () => guarded(async () => {
        const b = { title: title.value, description: desc.value, severity: sev.value };
        if (det.value) b.detected_at = new Date(det.value).toISOString();
        if (est.value) b.affected_estimate = Number(est.value);
        const inc = await post("/api/admin/privacy/incidents", b);
        aStatus(`Recorded ${inc.ref}.`); paIncidents();
      }, aStatus) }, "Record incident")));
}
function incidentCard(i) {
  const later = INC_STATUSES.slice(INC_STATUSES.indexOf(i.status));
  const st = select(later.map((s) => [s, s]));
  const note = input({ maxlength: 4000, placeholder: "What was done" });
  const board = h("input", { type: "checkbox" });
  const ppl = h("input", { type: "checkbox" });
  return h("div", { class: "incident" },
    h("h3", {}, `${i.ref}: ${i.title} `, badge(i.severity, { critical: "high", high: "high", medium: "medium" }[i.severity]),
      " ", badge(i.status, i.status === "closed" ? "ok" : "info"), i.report_overdue ? badge("Board report overdue", "high") : null),
    h("p", { class: "muted" }, `Detected ${when(i.detected_at)} · report by ${when(i.report_deadline)} · Board notified: ${when(i.board_notified_at)} · people notified: ${when(i.principals_notified_at)}`),
    h("p", {}, i.description),
    h("details", {}, h("summary", {}, `History (${i.events.length})`), h("ol", { class: "timeline" }, i.events.map((e) => h("li", {},
      h("b", {}, e.kind.replaceAll("_", " ")), e.to ? ` → ${e.to}` : "", h("span", { class: "muted" }, ` · ${when(e.at)}`), e.note ? h("p", {}, e.note) : null)))),
    i.status === "closed" ? null : h("div", { class: "inline-form" }, st, note,
      h("label", { class: "check" }, board, " Board notified"), h("label", { class: "check" }, ppl, " People notified"),
      h("button", { class: "btn btn-small", type: "button", onclick: () => guarded(async () => {
        await post(`/api/admin/privacy/incidents/${i.ref}/update`, { note: note.value, status: st.value,
          board_notified: board.checked, principals_notified: ppl.checked });
        aStatus(`${i.ref} updated.`); paIncidents();
      }, aStatus) }, "Update")));
}

async function paAccess() {
  const days = select([["1", "Last 24 hours"], ["7", "Last 7 days"], ["30", "Last 30 days"], ["90", "Last 90 days"]]);
  days.value = store.get("pa-access-days") || "30";
  const out = h("div");
  const note = textarea({ maxlength: 4000, placeholder: "What you checked and any follow-up" });
  const draw = async () => {
    store.set("pa-access-days", days.value);
    const r = await api("/api/admin/privacy/access-review", { days: days.value });
    out.replaceChildren(
      h("p", {}, `${r.users.length} users accessed data; ${r.flagged} flagged. `,
        r.last_review ? h("span", { class: "muted" }, `Last sign-off ${when(r.last_review.at)}: ${r.last_review.note}`) : "No sign-off yet."),
      table(["User", "Organisation", "Searches", "Name searches", "Reports", "Refused", "Purposes", "Flags"], r.users.map((u) => h("tr", { class: u.flags.length ? "is-flagged" : null },
        h("td", {}, u.user, h("div", { class: "muted" }, `${u.email} · ${ROLE_NAMES[u.role] || u.role}`)), h("td", {}, u.organisation || "–"),
        h("td", { class: "num" }, u.searches), h("td", { class: "num" }, u.name_searches), h("td", { class: "num" }, `${u.report_views} (${u.distinct_properties} properties)`),
        h("td", { class: "num" }, u.denied), h("td", {}, Object.entries(u.purposes).map(([k, n]) => `${k} ${n}`).join(", ") || "–"),
        h("td", {}, u.flags.map((f) => badge(f, "medium")))))));
  };
  days.addEventListener("change", () => guarded(draw, aStatus));
  body(card("Data access review",
    h("p", {}, "Who searched and opened reports, under which purposes, and what was refused. Opening this view is logged."),
    field("Period", days), out,
    h("h3", {}, "Sign off this review"), field("Note", note),
    h("button", { class: "btn btn-primary", type: "button", onclick: () => guarded(async () => {
      await post("/api/admin/privacy/access-review", { days: Number(days.value), note: note.value });
      aStatus("Review signed off."); draw();
    }, aStatus) }, "Sign off")));
  await draw();
}

async function paOrgs() {
  const o = await api("/api/admin/organisations");
  const name = input({ maxlength: 160 });
  const kind = select(o.kinds.map((k) => [k, k.replace("_", " ")]));
  const uemail = select(o.users.filter((u) => u.role === "bank" || u.role === "official").map((u) => [u.email, `${u.email} (${ROLE_NAMES[u.role]})`]));
  const uorg = select([["", "No organisation"], ...o.organisations.map((x) => [String(x.id), x.name])]);
  const unote = input({ maxlength: 500 });
  const orgName = Object.fromEntries(o.organisations.map((x) => [x.id, x.name]));
  body(
    card("Organisations",
      h("p", {}, "Bank and official users must belong to an active organisation to search. Suspending one stops all its users at once."),
      table(["Name", "Kind", "Users", "Status", ""], o.organisations.map((x) => h("tr", {},
        h("td", {}, x.name), h("td", {}, x.kind.replace("_", " ")), h("td", { class: "num" }, x.users),
        h("td", {}, badge(x.active ? "active" : "suspended", x.active ? "ok" : "high")),
        h("td", {}, h("button", { class: "btn btn-small", type: "button", onclick: () => guarded(async () => {
          const n = prompt(`Why ${x.active ? "suspend" : "reactivate"} ${x.name}?`);
          if (!n) return;
          await post(`/api/admin/organisations/${x.id}/active`, { active: !x.active, note: n });
          aStatus(`${x.name} ${x.active ? "suspended" : "reactivated"}.`); paOrgs();
        }, aStatus) }, x.active ? "Suspend" : "Reactivate"))))),
      h("h3", {}, "Add an organisation"), field("Name", name), field("Kind", kind),
      h("button", { class: "btn", type: "button", onclick: () => guarded(async () => {
        await post("/api/admin/organisations", { name: name.value, kind: kind.value });
        aStatus("Organisation added."); paOrgs();
      }, aStatus) }, "Add")),
    card("Users' organisations",
      table(["User", "Role", "Organisation"], o.users.map((u) => h("tr", {}, h("td", {}, `${u.name} <${u.email}>`),
        h("td", {}, ROLE_NAMES[u.role]), h("td", {}, orgName[u.organisation_id] || (["bank", "official"].includes(u.role) ? badge("none: can't search", "high") : "–"))))),
      h("h3", {}, "Change a user's organisation"), field("User", uemail), field("Organisation", uorg), field("Why", unote),
      h("button", { class: "btn", type: "button", onclick: () => guarded(async () => {
        await post("/api/admin/users/organisation", { email: uemail.value, organisation_id: uorg.value ? Number(uorg.value) : null, note: unote.value });
        aStatus("Saved."); paOrgs();
      }, aStatus) }, "Save")));
}
