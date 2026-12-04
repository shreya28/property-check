"use strict";
// Security pages: "Security" (two-factor, sessions, sign-in history) for every user, the two-factor
// step of sign-in, and "Security admin" (monitoring, users, sessions) for administrators.
// Uses h(), $(), api(), post(), state from app.js and field(), input(), table(), card(), badge(), when(),
// guarded(), statusLine() from privacy.js. Everything goes into the DOM as text, never as HTML.

const SEC_ACTIONS = {
  login: "Signed in", login_sso: "Signed in with SSO", login_failed: "Failed sign-in", logout: "Signed out",
  mfa_failed: "Wrong two-factor code", mfa_recovery_used: "Used a recovery code", account_locked: "Account locked",
  credential_stuffing: "Many accounts tried from one IP", session_suspicious: "Suspicious session",
  rate_limited: "Rate limit hit", access_denied_burst: "Burst of refused requests",
  admin_route_denied: "Non-admin tried an admin page", unusual_search: "Unusual search volume",
  unusual_reports: "Unusual report volume", sso_failed: "SSO sign-in failed",
  mfa_enrolled: "Two-factor turned on", mfa_disabled: "Two-factor turned off", mfa_reset: "Two-factor reset",
  recovery_codes_regenerated: "New recovery codes", session_revoked: "Session ended",
  sessions_revoked_all: "Sessions ended", user_role_changed: "Role changed", user_active_changed: "Account (de)activated",
  user_unlocked: "Account unlocked", user_organisation_changed: "Organisation changed",
  organisation_suspended: "Organisation suspended", organisation_activated: "Organisation reactivated",
  security_viewed: "Viewed security dashboard", mfa_keys_rotated: "Two-factor keys rotated",
};
const SEV_TONE = { info: "", warning: "medium", high: "high" };
const SADMIN_TABS = [["overview", "Monitoring"], ["users", "Users"], ["sessions", "Sessions"]];
const sStatus = (m, e) => statusLine("#security-status", m, e);
const saStatus = (m, e) => statusLine("#sadmin-status", m, e);

function device(ua) {
  if (!ua) return "Unknown device";
  const b = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome"
    : /Safari\//.test(ua) ? "Safari" : ua.split(" ")[0].slice(0, 24);
  const os = /Windows/.test(ua) ? "Windows" : /Mac OS X/.test(ua) ? "macOS" : /Android/.test(ua) ? "Android"
    : /iPhone|iPad/.test(ua) ? "iOS" : /Linux/.test(ua) ? "Linux" : "";
  return os ? `${b} on ${os}` : b;
}
const flags = (list) => (list || []).map((f) => badge(f.replaceAll("_", " "), "high"));
const codeInput = (props) => input({ inputmode: "numeric", autocomplete: "one-time-code", maxlength: 24,
  pattern: "[A-Za-z0-9 -]*", ...props });

// ---------------------------------------------------------------- sign-in: two-factor step
function showMfa(message) {
  for (const v of VIEWS) $(`#view-${v}`).hidden = v !== "mfa";
  $("#view-login").hidden = true;
  $("#tabs").hidden = true;
  const err = $("#mfa-error");
  err.textContent = message || "";
  err.hidden = !message;
  $("#mfa-code").value = "";
  $("#mfa-code").focus();
}

async function submitMfa(e) {
  e.preventDefault();
  const code = $("#mfa-code").value.trim();
  const err = $("#mfa-error");
  if (!code) { err.textContent = "Enter the 6-digit code from your app, or a recovery code."; err.hidden = false; return; }
  const btn = $("#mfa-btn");
  btn.disabled = true;
  try {
    const res = await fetch("/api/auth/mfa", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) });
    const body = await res.json().catch(() => ({}));
    if (res.status === 401 && /expired|again/i.test(body.detail || "")) {
      $("#view-mfa").hidden = true;
      showLogin(body.detail);
      return;
    }
    if (!res.ok) throw new Error(errorMessage(body, res.status));
    state.me = body;
    location.hash = "#search";
    await afterSignIn();
  } catch (ex) {
    err.textContent = ex.message;
    err.hidden = false;
    $("#mfa-code").select();
  } finally {
    btn.disabled = false;
  }
}

async function loadSsoOptions() {
  try {
    const res = await fetch("/api/auth/sso/providers", { credentials: "same-origin" });
    const { providers } = await res.json();
    const box = $("#sso-options");
    box.replaceChildren(...(providers || []).map((p) =>
      h("a", { class: "btn", href: `/api/auth/sso/${encodeURIComponent(p.id)}/start` }, p.name)));
    box.hidden = !(providers || []).length;
  } catch { /* SSO is optional */ }
}

// ---------------------------------------------------------------- my security
async function loadSecurity() {
  const root = $("#security-body");
  root.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  try {
    const d = await api("/api/security/me");
    const restricted = state.me.session && state.me.session.restricted;
    root.replaceChildren(...[
      restricted ? h("div", { class: "error-box", role: "alert" },
        "Your role must use two-factor authentication. Set it up below to continue.") : null,
      mfaCard(d.mfa),
      restricted ? null : sessionsCard(d.sessions),
      restricted ? null : historyCard(d.history),
      h("p", { class: "muted" }, `Sessions end after ${d.policy.session_hours} hours, or after ${d.policy.idle_minutes} `
        + "minutes without activity. Two-factor is required for: "
        + (d.policy.mfa_required_roles.map((r) => ROLE_NAMES[r] || r).join(", ") || "nobody") + "."),
    ].filter(Boolean));
  } catch (e) {
    root.replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}

function mfaCard(m) {
  if (!m.available && !m.enabled) {
    return card("Two-factor authentication", h("p", {}, "Two-factor isn't available on this server yet "
      + "(no encryption key is configured). Tell your administrator."));
  }
  if (!m.enabled) {
    const area = h("div", {});
    const start = h("button", { class: "btn btn-primary", type: "button" }, "Set up two-factor");
    start.onclick = () => guarded(async () => { area.replaceChildren(await enrolForm()); start.hidden = true; }, sStatus);
    return card("Two-factor authentication",
      h("p", {}, "Off. With two-factor on, signing in also needs a 6-digit code from an authenticator app "
        + "(for example Google Authenticator, Microsoft Authenticator, FreeOTP or Aegis)."),
      m.required ? h("p", {}, badge("Required for your role", "medium")) : null, start, area);
  }
  const code = codeInput({ placeholder: "123456" });
  const regen = h("button", { class: "btn", type: "button" }, "New recovery codes");
  const out = h("div", {});
  regen.onclick = () => guarded(async () => {
    const r = await post("/api/security/mfa/recovery-codes", { code: code.value });
    out.replaceChildren(recoveryCodes(r.recovery_codes));
    sStatus("New recovery codes created. The old ones no longer work.");
  }, sStatus);
  const off = h("button", { class: "btn btn-danger", type: "button" }, "Turn off two-factor");
  off.onclick = () => guarded(async () => {
    if (!confirm("Turn off two-factor authentication? Signing in will need only your password.")) return;
    await post("/api/security/mfa/disable", { code: code.value });
    state.me = await api("/api/me");
    sStatus("Two-factor is off.");
    loadSecurity();
  }, sStatus);
  return card("Two-factor authentication",
    h("p", {}, badge("On", "ok"), ` since ${when(m.enabled_at)}. ${m.recovery_codes_left} recovery code(s) left.`),
    m.recovery_codes_left <= 3 ? h("p", { class: "form-error" }, "You're running out of recovery codes. Create new ones.") : null,
    field("Current code from your app (needed for the actions below)", code),
    h("div", { class: "inline-form" }, regen, m.required ? null : off), out);
}

async function enrolForm() {
  const s = await post("/api/security/mfa/setup");
  const code = codeInput({ placeholder: "123456", required: true });
  const result = h("div", {});
  const confirmBtn = h("button", { class: "btn btn-primary", type: "submit" }, "Turn on");
  const form = h("form", { class: "stack" },
    h("ol", {},
      h("li", {}, "Open your authenticator app and scan this code."),
      h("li", {}, "Enter the 6-digit code the app shows.")),
    h("img", { src: s.qr, alt: "QR code for your authenticator app", width: 200, height: 200, class: "qr" }),
    h("p", { class: "muted" }, "Can't scan? Enter this key in the app instead: ", h("code", { class: "secret" }, s.secret)),
    field("Code from the app", code), confirmBtn, result);
  form.onsubmit = (e) => {
    e.preventDefault();
    guarded(async () => {
      confirmBtn.disabled = true;
      try {
        const r = await post("/api/security/mfa/confirm", { code: code.value });
        state.me.csrf = r.csrf;   // the session was renewed
        const done = h("button", { class: "btn btn-primary", type: "button" }, "I've saved them. Continue");
        done.onclick = () => guarded(async () => {
          state.me = await api("/api/me");
          sStatus(null);
          location.hash = "#search";
          await afterSignIn();
        }, sStatus);
        form.replaceChildren(h("p", {}, r.message), recoveryCodes(r.recovery_codes), done);
      } finally {
        confirmBtn.disabled = false;
      }
    }, sStatus);
  };
  return form;
}

function recoveryCodes(codes) {
  return h("div", { class: "panel" }, h("h3", {}, "Recovery codes"),
    h("p", { class: "muted" }, "Each code works once, if you lose your phone. Store them somewhere safe and private."),
    h("ol", { class: "codes" }, codes.map((c) => h("li", {}, h("code", {}, c)))));
}

function sessionsCard(list) {
  const others = list.filter((s) => !s.current).length;
  const all = h("button", { class: "btn", type: "button", disabled: !others }, "Sign out everywhere else");
  all.onclick = () => guarded(async () => {
    await post("/api/security/sessions/revoke-all", { include_current: false });
    sStatus("Signed out of every other session.");
    loadSecurity();
  }, sStatus);
  return card("Where you're signed in",
    table(["Device", "IP", "Signed in", "Last active", "", ""], list.map((s) => {
      const end = h("button", { class: "linklike", type: "button" }, s.current ? "Sign out" : "End");
      end.onclick = () => guarded(async () => {
        const r = await post(`/api/security/sessions/${s.id}/revoke`);
        if (r.signed_out) { state.me = null; showLogin("You've signed out."); return; }
        sStatus("Session ended.");
        loadSecurity();
      }, sStatus);
      return h("tr", { class: (s.suspicious || []).length ? "is-flagged" : null },
        h("td", {}, device(s.user_agent), s.current ? " " : "", s.current ? badge("this browser", "ok") : null,
          s.method !== "password" ? badge(s.method, "info") : null, ...flags(s.suspicious)),
        h("td", {}, s.ip || "–"), h("td", {}, when(s.started_at)), h("td", {}, when(s.last_seen_at)),
        h("td", {}, s.mfa ? badge("2FA", "ok") : ""), h("td", {}, end));
    })), all);
}

function historyCard(list) {
  return card("Recent sign-in activity",
    list.length ? table(["When", "What", "IP", "Detail"], list.map((e) => h("tr", { class: e.severity === "high" ? "is-flagged" : null },
      h("td", {}, when(e.time)), h("td", {}, SEC_ACTIONS[e.action] || e.action), h("td", {}, e.ip || "–"),
      h("td", {}, e.redacted ? "(redacted)" : e.outcome || ""))))
      : h("p", { class: "muted" }, "Nothing yet."),
    h("p", { class: "muted" }, "Something you don't recognise? Sign out everywhere, change your password, and tell your administrator."));
}

// ---------------------------------------------------------------- administrators
async function loadSecurityAdmin(sub) {
  const tab = SADMIN_TABS.some(([k]) => k === sub) ? sub : "overview";
  $("#sadmin-tabs").replaceChildren(...SADMIN_TABS.map(([k, label]) =>
    h("a", { href: `#sadmin/${k}`, "aria-current": k === tab ? "page" : null }, label)));
  saStatus(null);
  const root = $("#sadmin-body");
  root.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  try {
    if (tab === "overview") await saOverview(root);
    if (tab === "users") await saUsers(root);
    if (tab === "sessions") await saSessions(root);
  } catch (e) {
    root.replaceChildren(h("div", { class: "error-box", role: "alert" }, e.message));
  }
}

async function saOverview(root, opts = {}) {
  const hours = opts.hours || 24;
  const d = await api("/api/admin/security/overview", { hours, severity: opts.severity || "", action: opts.action || "" });
  const s = d.summary;
  const stat = (n, label, tone) => h("div", { class: `stat ${n && tone ? "is-" + tone : ""}` }, h("b", {}, String(n)), h("span", {}, label));
  const period = select([["24", "Last 24 hours"], ["168", "Last 7 days"], ["720", "Last 30 days"]], {});
  period.value = String(hours);
  const sev = select([["", "All severities"], ["high", "High"], ["warning", "Warning"], ["info", "Info"]], {});
  sev.value = opts.severity || "";
  const act = select([["", "All events"], ...d.actions.map((a) => [a, SEC_ACTIONS[a] || a])], {});
  act.value = opts.action || "";
  const refresh = () => guarded(() => saOverview(root, { hours: Number(period.value), severity: sev.value, action: act.value }), saStatus);
  period.onchange = refresh; sev.onchange = refresh; act.onchange = refresh;
  const cfg = d.config;
  root.replaceChildren(
    h("div", { class: "stat-row" },
      stat(s.failed_logins, "failed sign-ins", "medium"), stat(s.mfa_failures, "wrong 2FA codes", "medium"),
      stat(s.locked_accounts, "locked accounts", "high"), stat(s.rate_limited, "rate-limit hits", "medium"),
      stat(s.denied, "refused requests", "medium"), stat(s.alerts, "alerts", "high"),
      stat(s.privilege_changes, "privilege changes", "info"), stat(s.active_sessions, "active sessions"),
      stat(s.users_without_required_mfa, "need 2FA set-up", "medium")),
    card("Configuration",
      h("p", {}, `Environment: ${cfg.environment}. Two-factor required for: ${cfg.mfa_required_roles.join(", ") || "nobody"}. `,
        cfg.mfa_keys_configured ? badge("2FA keys set", "ok") : badge("2FA keys missing", "high"), " ",
        cfg.rate_limiting ? badge("rate limiting on", "ok") : badge("rate limiting OFF", "high"), " ",
        cfg.cookie_secure ? badge("secure cookies", "ok") : badge("cookies over http", "medium"), " ",
        badge(cfg.sso.length ? `SSO: ${cfg.sso.map((x) => x.name).join(", ")}` : "SSO off", "")),
      h("p", { class: "muted" }, "Run `property-check security-audit` on the server for the full configuration check.")),
    d.missing_mfa.length || d.locked.length || d.suspicious_sessions.length || d.top_failed_ips.length
      ? card("Needs attention",
        d.missing_mfa.length ? h("p", {}, h("b", {}, "Two-factor not set up: "), d.missing_mfa.map((u) => `${u.email} (${u.role})`).join(", ")) : null,
        d.locked.length ? h("p", {}, h("b", {}, "Locked: "), d.locked.map((u) => `${u.email} until ${when(u.until)}`).join(", ")) : null,
        d.suspicious_sessions.length ? h("p", {}, h("b", {}, "Suspicious sessions: "),
          d.suspicious_sessions.map((x) => `${x.user} from ${x.ip || "?"} (${x.reasons.join(", ")})`).join("; ")) : null,
        d.top_failed_ips.length ? table(["IP", "Failed sign-ins", "Accounts tried"], d.top_failed_ips.map((x) =>
          h("tr", { class: x.accounts >= 5 ? "is-flagged" : null }, h("td", {}, x.ip), h("td", {}, String(x.failures)), h("td", {}, String(x.accounts))))) : null)
      : null,
    card("Security events",
      h("div", { class: "filter-row" }, field("Period", period), field("Severity", sev), field("Event", act)),
      d.events.length ? table(["When", "Severity", "Event", "User", "IP", "Detail"], d.events.map((e) =>
        h("tr", { class: e.severity === "high" ? "is-flagged" : null },
          h("td", {}, when(e.time)), h("td", {}, badge(e.severity, SEV_TONE[e.severity])),
          h("td", {}, SEC_ACTIONS[e.action] || e.action), h("td", {}, e.user || e.query || "–"), h("td", {}, e.ip || "–"),
          h("td", {}, e.redacted ? "(redacted)" : [e.user && e.query && e.query !== e.user ? e.query : "", e.outcome].filter(Boolean).join(" · ")))))
        : h("p", { class: "muted" }, "No security events in this period.")));
}

const askNote = (what) => {
  const n = prompt(`Reason (recorded in the audit log): ${what}`);
  if (n === null) return null;
  if (n.trim().length < 3) { alert("Give a reason of at least 3 characters."); return null; }
  return n.trim();
};

async function saUsers(root) {
  const d = await api("/api/admin/users");
  const act = (label, fn, cls) => {
    const b = h("button", { class: cls || "linklike", type: "button" }, label);
    b.onclick = () => guarded(async () => { if (await fn() !== false) await saUsers(root); }, saStatus);
    return b;
  };
  root.replaceChildren(card("Users",
    h("p", { class: "muted" }, "Role, activation, two-factor and lockout changes need a two-factor session and a reason, "
      + "end the user's sessions, and are recorded as security events. Users are created on the server with "
      + "`property-check create-user`."),
    table(["User", "Role", "Organisation", "2FA", "Status", "Sessions", "Actions"], d.users.map((u) => {
      const role = select(d.roles.map((r) => [r, ROLE_NAMES[r] || r]), { "aria-label": `Role for ${u.email}`, disabled: u.self });
      role.value = u.role;
      role.onchange = () => guarded(async () => {
        const note = askNote(`change ${u.email} to ${role.value}`);
        if (!note) { role.value = u.role; return; }
        await post(`/api/admin/users/${u.id}/role`, { role: role.value, note });
        saStatus(`${u.email} is now ${ROLE_NAMES[role.value] || role.value}. Their sessions were ended.`);
        await saUsers(root);
      }, (m, e) => { role.value = u.role; saStatus(m, e); });
      return h("tr", { class: !u.active ? "is-redacted" : u.locked ? "is-flagged" : null },
        h("td", {}, h("b", {}, u.name), h("br"), h("span", { class: "muted" }, u.email), u.self ? badge("you", "info") : null),
        h("td", {}, role), h("td", {}, u.organisation || "–"),
        h("td", {}, u.mfa ? badge("on", "ok") : u.mfa_required ? badge("required, not set up", "high") : badge("off", "")),
        h("td", {}, u.active ? (u.locked ? badge("locked", "high") : badge("active", "ok")) : badge("deactivated", "")),
        h("td", {}, String(u.sessions)),
        h("td", { class: "actions" }, u.self ? h("span", { class: "muted" }, "–") : [
          act(u.active ? "Deactivate" : "Activate", async () => {
            const note = askNote(`${u.active ? "deactivate" : "activate"} ${u.email}`); if (!note) return false;
            await post(`/api/admin/users/${u.id}/active`, { active: !u.active, note });
          }),
          u.mfa ? act("Reset 2FA", async () => {
            const note = askNote(`remove two-factor from ${u.email} (they must set it up again)`); if (!note) return false;
            await post(`/api/admin/users/${u.id}/mfa-reset`, { note });
          }) : null,
          u.locked ? act("Unlock", async () => {
            const note = askNote(`unlock ${u.email}`); if (!note) return false;
            await post(`/api/admin/users/${u.id}/unlock`, { note });
          }) : null,
          u.sessions ? act("End sessions", async () => {
            const note = askNote(`sign ${u.email} out everywhere`); if (!note) return false;
            await post(`/api/admin/users/${u.id}/revoke-sessions`, { note });
          }) : null,
        ]));
    }))));
}

async function saSessions(root) {
  const d = await api("/api/admin/security/sessions");
  root.replaceChildren(card("Active sessions",
    d.sessions.length ? table(["User", "Device", "IP", "Signed in", "Last active", "Flags", ""], d.sessions.map((s) => {
      const end = h("button", { class: "linklike", type: "button", disabled: s.current }, s.current ? "this session" : "End");
      end.onclick = () => guarded(async () => {
        const note = askNote(`end ${s.user}'s session`); if (!note) return;
        await post(`/api/admin/security/sessions/${s.id}/revoke`, { note });
        saStatus("Session ended.");
        await saSessions(root);
      }, saStatus);
      return h("tr", { class: (s.suspicious || []).length ? "is-flagged" : null },
        h("td", {}, s.user, " ", badge(ROLE_NAMES[s.role] || s.role, "")), h("td", {}, device(s.user_agent)),
        h("td", {}, s.ip || "–"), h("td", {}, when(s.started_at)), h("td", {}, when(s.last_seen_at)),
        h("td", {}, s.mfa ? badge("2FA", "ok") : null, s.restricted ? badge("set-up only", "medium") : null,
          s.method !== "password" ? badge(s.method, "info") : null, ...flags(s.suspicious)),
        h("td", {}, end));
    })) : h("p", { class: "muted" }, "No active sessions.")));
}
