# Security

How Property Check protects accounts, sessions and the API, and how to operate it safely.
OWASP Top 10 (2021) and the OWASP ASVS are the baseline. This is an engineering description,
**not** a certification or a penetration-test report. No external security review has been done yet.

Contents: [Overview](#overview) · [Two-factor](#two-factor-authentication) · [Sessions](#sessions) ·
[Rate limits](#rate-limits-and-abuse-protection) · [SSO](#single-sign-on) · [Secrets](#secrets) ·
[Monitoring](#security-monitoring) · [Audit command](#security-audit) · [Hardening review](#hardening-review-owasp) ·
[Runbooks](#runbooks) · [Known limitations](#known-limitations)

## Overview

| Control | Where |
|---|---|
| Argon2id passwords, lockout, roles | `auth.py` (unchanged from milestone 1) |
| Two-factor (TOTP + recovery codes) | `mfa.py`, `security_api.py`, `web/security.js` |
| Sessions (rotation, idle and absolute expiry, revocation, history) | `auth.py`, `security_api.py` |
| Rate limits and abuse detection | `ratelimit.py`, `security.py`, `api.py` |
| SSO (OIDC / OAuth2; off by default) | `sso.py`, `config/sso.toml` |
| Secrets loading and log redaction | `secretstore.py`, `logsafe.py` |
| Configuration audit and safe start-up | `secaudit.py`, `property-check security-audit` |
| Schema | `migrations/versions/0006_security.py` |

All tools are free and open source: `segno` (QR codes, BSD), `PyJWT` (MIT), `cryptography`
(Apache/BSD), `pip-audit` (Apache, dev only). No paid service is needed.

## Two-factor authentication

- **Method:** TOTP (RFC 6238: SHA-1, 6 digits, 30-second steps, ±1 step of clock drift). It works with any
  standard authenticator app. Enrolment shows a QR code (rendered locally as SVG, never sent to a third
  party) and the key for manual entry.
- **Who must use it:** `PC_MFA_REQUIRED_ROLES` (default `official,admin`). Others may turn it on themselves.
- **Enforcement:** a user whose role requires two-factor and who hasn't set it up gets a *restricted*
  session. It can only reach their own account, the Security page and two-factor setup. Every other API
  call returns 403 `mfa_enrolment_required`, and the UI shows only the Security tab.
- **Sign-in:** a correct password for an enrolled user doesn't create a session. It creates a five-minute
  challenge (`login_challenges`, token stored as SHA-256, `pc_mfa` cookie scoped to `/api/auth`,
  `SameSite=Strict`). The code must then be posted to `/api/auth/mfa`. Five wrong codes end the
  challenge. Wrong codes also count towards the account lockout, so a stolen password can't be
  used to brute-force codes.
- **Replay:** the last accepted time step is stored; a code can't be used twice, even within its window.
- **Recovery codes:** ten 80-bit codes, shown once and stored only as SHA-256 hashes. Each works once;
  a database trigger (`mfa_recovery_codes_single_use`) refuses to make a used code usable again.
  Making a new set needs a current code and invalidates the old set.
- **Secret storage:** TOTP secrets are encrypted with Fernet (AES-128-CBC + HMAC-SHA256) under
  `PC_MFA_ENCRYPTION_KEYS`. They are never stored in plain text, and never returned after enrolment.
- **Step-up:** privilege changes (role, activation, two-factor reset, organisation membership, organisation
  suspension) need a session that passed two-factor (403 `mfa_session_required` otherwise).
- **Disabling:** users whose role requires two-factor can't turn it off. An administrator (or the CLI) can
  reset it, which ends all of that user's sessions; the user then re-enrols at next sign-in.

## Sessions

| Setting | Default | Meaning |
|---|---|---|
| `PC_SESSION_HOURS` | 8 | Absolute lifetime for citizens and banks |
| `PC_SESSION_HOURS_PRIVILEGED` | 4 | Absolute lifetime for officials and admins |
| `PC_SESSION_IDLE_MINUTES` | 30 | Ends a session with no requests for this long |
| `PC_SESSION_ROTATE_MINUTES` | 15 | Issues a new token this often; the old one works for 60 more seconds |
| `PC_MAX_SESSIONS_PER_USER` | 5 | Oldest sessions end beyond this |

- Tokens are 256-bit random values. Only their SHA-256 is stored. A rotated session keeps its public
  `family_id`, which is what the UI and API use to list and end sessions.
- Over HTTPS the cookie is `__Host-pc_session` (`Secure`, `HttpOnly`, `SameSite=Strict`, `Path=/`, no domain).
- **Security** tab: every signed-in device (browser, IP, start, last activity, two-factor), end one or all
  others, and recent sign-in activity, including failed attempts on the account.
- **Suspicious sessions:** a change of browser or IP mid-session is flagged on the session and recorded once
  as `session_suspicious` (high). A sign-in from an IP not seen in that account's recent sign-ins is marked
  `new_ip`. Sessions are flagged, not killed, because mobile networks change IPs often.
- Ending a session, logging out, deactivating a user, resetting two-factor, changing someone's role or
  organisation, and suspending an organisation all revoke the affected sessions immediately.

## Rate limits and abuse protection

Fixed-window counters in a PostgreSQL `UNLOGGED` table (`rate_counters`): no Redis or paid service,
and correct across several app processes. A refused request gets `429` with `Retry-After`. The first refusal
in each window is recorded as `rate_limited`.

| Limit (`PC_…`) | Default |
|---|---|
| `RL_API_PER_IP_MINUTE` (all `/api/`) | 300 |
| `RL_LOGIN_PER_IP_15MIN` | 30 |
| `RL_LOGIN_PER_ACCOUNT_15MIN` | 10 |
| `RL_MFA_PER_USER_15MIN` | 10 |
| `RL_SEARCH_PER_USER_MINUTE` / `_DAY` | 30 / 1000 |
| `RL_SEARCH_PER_IP_MINUTE` | 60 |
| `RL_REPORT_PER_USER_MINUTE` | 60 |
| `RL_WRITE_PER_USER_MINUTE` | 60 |

`PC_RATE_LIMIT_ENABLED=false` turns them off (the audit flags it, and production refuses to start).
Per-IP limits trust `X-Forwarded-For` only from `PC_TRUSTED_PROXIES` (default `127.0.0.1`).

**Brute force:** per-account lockout (5 failures, 15 minutes) plus per-account and per-IP sign-in limits.
Failures for many different accounts from one IP raise `credential_stuffing`.
**Search abuse:** besides the limits, a user over `PC_MON_SEARCHES_PER_HOUR` (150) or
`PC_MON_REPORTS_PER_HOUR` (100) raises `unusual_search` / `unusual_reports`.
The milestone 3 name-search limits still apply.

**Requests:** bodies over `PC_MAX_BODY_BYTES` (1 MB; uploads 7.4 MB) get 413, and query strings over
`PC_MAX_QUERY_BYTES` get 414. Every JSON body is validated by a strict schema that rejects unknown fields
(422). Validation errors never echo the submitted values back.

## Single sign-on

Off by default. `config/sso.toml` ships with `enabled = false` and a commented example. **No
organisation's identity provider or credentials are configured, and none are invented here.** Adding one
needs that organisation's IdP details and a client secret from them.

- **OIDC** (authorisation code + PKCE S256, `state`, `nonce`). The ID token's signature is checked against
  the provider's JWKS, along with issuer, audience, expiry and nonce. Only the provider's asymmetric
  algorithms are accepted: never `none` or HS256. **OAuth2** providers without OIDC use their userinfo endpoint.
- **SAML** is recognised in the configuration but deliberately not implemented. Doing it safely needs a
  vetted XML-signature library and the organisation's metadata. A SAML entry is reported as unavailable.
- **No automatic accounts:** SSO only signs in existing users. The email must be verified by the provider,
  be in `allowed_email_domains`, and belong to a user of that provider's organisation. Administrators can't
  use SSO.
- Two-factor still applies to SSO sign-ins unless the provider entry sets `trust_idp_mfa = true` *and*
  the ID token's `amr` claim asserts multi-factor.
- Client secrets come only from environment variables named `PC_SSO_*`. The config file is rejected
  if it contains a secret.

## Secrets

Every secret is read through `secretstore`, in this order:

1. environment variable `NAME`
2. file named by `NAME_FILE` (Docker secrets, Vault Agent templates)
3. `PC_SECRETS_DIR/<name in lower case>` (Kubernetes secret volumes, AWS / GCP / Azure secrets CSI drivers)
4. `.env` (development and testing only; never read in staging or production; gitignored and excluded from the
   Docker image)

| Secret | Purpose |
|---|---|
| `PC_DATABASE_URL` | Database connection, including its password |
| `PC_MFA_ENCRYPTION_KEYS` | Fernet keys for two-factor secrets, newest first, comma-separated |
| `PC_ARCHIVE_KEY` | Fernet key for encrypted retention archives (milestone 3) |
| `PC_SSO_<ID>_CLIENT_SECRET` | Per identity provider, only if SSO is used |
| `PC_BACKUP_KEY` | Fernet key(s) that encrypt database backups, newest first (milestone 5). Required in staging and production |
| `PC_MIGRATION_DATABASE_URL` | Schema-owner connection used only by migrations, so the app's own role has no DDL rights |
| `PC_METRICS_TOKEN` | Bearer token for `/metrics`; without it staging and production don't serve metrics |
| `PC_ALERT_WEBHOOK_URL` | Where operational alerts are posted (https only outside development) |
| `PC_ERROR_TRACKING_DSN` | Optional GlitchTip/Sentry DSN; events are scrubbed before sending |
| `PC_S3_ACCESS_KEY_ID`, `PC_S3_SECRET_ACCESS_KEY` | Only if documents are kept in object storage and the platform gives no role |
| `POSTGRES_PASSWORD`, `PC_DB_OWNER_PASSWORD`, `PC_DB_APP_PASSWORD`, `PC_DB_BACKUP_PASSWORD` | Compose deployments: the database superuser and the three least-privilege roles ([DEPLOYMENT.md](DEPLOYMENT.md#containers)) |
| `PC_<SOURCE>_API_TOKEN` | Per data source, only once official access exists |

- No secret is in code, config files or the image. `security-audit` reports a secret only as
  present, absent or malformed, and says where it came from. It never prints the value.
- **Logs:** `logsafe` masks every secret value read through `secretstore`, passwords in URLs,
  `Authorization` and bearer tokens, session cookies, and credential-like `key=value` pairs. Access logs also
  drop query strings, so search terms never reach logs.
- **Start-up:** with `PC_ENVIRONMENT=staging` or `production` the app refuses to start if the audit finds
  anything HIGH (for example cookies over HTTP, `PC_REQUIRE_HTTPS` off, rate limits off, admins without
  two-factor, a missing or malformed two-factor or backup key, a wildcard CORS origin, or, in production, no
  `PC_PRODUCTION_APPROVAL_REF` or demo data). `property-check check-config` runs the same checks, and
  `deploy/deploy.sh` runs it inside the new image before changing anything. In development and testing these
  only produce warnings.

### Rotation procedures

- **Two-factor key:** `property-check security new-mfa-key`, then put the new key *first* in
  `PC_MFA_ENCRYPTION_KEYS` (`new,old`) and restart. Run `property-check security rotate-mfa-keys` to
  re-encrypt every secret with the new key, then remove the old key and restart. Users notice nothing.
- **Archive key:** archives are read with the key that wrote them. Keep old keys (offline) for as long as
  archives encrypted with them are retained. New runs use the current key.
- **Database password:** change it in PostgreSQL, update the secret, restart app and worker. Sessions survive.
- **SSO client secret:** create a new secret at the provider, update `PC_SSO_<ID>_CLIENT_SECRET`, restart,
  then revoke the old one at the provider.
- **Backup key:** `property-check backup new-key`, put it *first* in `PC_BACKUP_KEY` (`new,old`), restart
  the backup service. New backups use the new key and old ones still decrypt. Remove the old key only after
  every backup made with it has been pruned, and run `backup verify` after each change. Losing every copy of
  a key makes its backups unreadable: keep it in two places, apart from the backups.
- **Metrics token:** set the new token in Prometheus and `PC_METRICS_TOKEN` together, then restart.
- **Database role passwords (Compose):** `ALTER ROLE pc_app PASSWORD …` as the superuser, update
  `PC_DB_APP_PASSWORD`, redeploy. The same for `pc_owner` and `pc_backup`.
- **Suspected session theft:** `property-check security revoke-sessions --email … --note "why"`, or the
  **Security admin › Sessions** screen.

## Security monitoring

Security events are `audit_log` entries (append-only; the database trigger still enforces it), each with
`details.severity` of `info`, `warning` or `high`:

| Area | Events |
|---|---|
| Sign-in | `login`, `login_sso`, `login_failed`, `logout`, `mfa_failed`, `mfa_recovery_used`, `sso_failed`, `account_locked` |
| Sessions | `session_revoked`, `sessions_revoked_all`, `session_suspicious` |
| Abuse | `rate_limited`, `credential_stuffing`, `unusual_search`, `unusual_reports`, `access_denied_burst` (`PC_MON_DENIED_PER_10MIN`), `admin_route_denied` |
| Two-factor | `mfa_enrolled`, `mfa_disabled`, `mfa_reset`, `recovery_codes_regenerated`, `mfa_keys_rotated` |
| Admin | `user_role_changed`, `user_active_changed`, `user_unlocked`, `user_organisation_changed`, `organisation_activated`, `organisation_suspended`, `security_viewed` |

**Security admin** (administrators only; opening it is audited) has three tabs:
- **Monitoring:** counts over the last 24 hours to 30 days, the configuration summary, accounts still
  needing two-factor, and filterable events.
- **Users:** role, active, two-factor reset, unlock, end sessions. Each needs a note, and the changes need
  a two-factor session.
- **Sessions:** all active sessions, with suspicious ones flagged.

Retention: personal sign-in and abuse events belong to the `auth_events` category of the privacy policy
(see [PRIVACY.md](PRIVACY.md)) and are redacted like other sign-in entries. Administrative security actions
are never redacted.

## security-audit

```bash
property-check security-audit            # config + installed versions + database checks
property-check security-audit --online   # also runs pip-audit against the OSV / PyPI advisory data
property-check security-audit --json     # machine-readable
property-check security-audit --no-db    # without a database connection
```

It reports:
- weak or missing settings, insecure cookies and missing or malformed secrets;
- disabled controls (rate limits, two-factor roles), CORS and proxy trust;
- installed packages older than known-fixed versions (`--online` for the full advisory check);
- missing protective triggers and an out-of-date migration head;
- active accounts that still need two-factor, administrator count, and dormant privileged accounts.

Each finding comes with a fix. The command exits with 1 if anything is HIGH, so CI can use it.

## Hardening review (OWASP)

| Area | Status |
|---|---|
| A01 Broken access control | Server-side role checks on every route. Organisation isolation from milestone 3. Privilege changes need a two-factor session and can't target oneself. Denied admin routes are recorded. Tests cover escalation attempts and cross-account session revocation. |
| A02 Cryptographic failures | Argon2id, SHA-256 token hashes, Fernet for TOTP secrets and archives, `Secure` / `__Host-` cookies and HSTS over HTTPS. **TLS itself must be provided in front of the app.** |
| A03 Injection | SQLAlchemy bound parameters only (tested with SQL payloads in search). The UI builds the DOM with `textContent`, never `innerHTML` with data. Strict CSP. |
| A04 Insecure design | Purpose-bound search, restricted sessions for un-enrolled privileged users, step-up, no automatic SSO accounts. |
| A05 Security misconfiguration | Production start-up guard; `security-audit`; headers: CSP (`default-src 'self'; object-src 'none'; frame-ancestors 'none'`…), `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, COOP / CORP, `Permissions-Policy`, `Cache-Control: no-store`; no server header. CORS is off unless exact origins are listed. |
| A06 Vulnerable components | `pip-audit` (via `security-audit --online`) and a minimum-version table. |
| A07 Identification and authentication failures | Lockout, rate limits, TOTP, replay protection, single-use recovery codes, session rotation, idle and absolute expiry, revocation. |
| A08 Software and data integrity | Append-only audit and source-record tables enforced by triggers. Recovery-code trigger. Migrations checked by the audit. |
| A09 Logging and monitoring failures | Security events with severity, dashboard, log redaction. **Alerting is not sent anywhere yet** (see limitations). |
| A10 SSRF | The app fetches only configured HTTPS URLs (connectors, SSO discovery); no user-supplied URL is fetched. |
| CSRF | `SameSite=Strict` session cookie plus a per-session token on every POST, kept across rotation. The SSO callback uses its own `SameSite=Lax` state cookie and a single-use `state`. |
| XSS | `textContent`-only rendering; CSP without `unsafe-inline`; uploaded documents are served with a `sandbox` CSP. |
| File upload | Size limit, type allow-list by content, PDFs with active content (`/JavaScript`, `/Launch`, embedded files, XFA) refused with 415. |
| Error handling | Generic error messages; validation errors omit submitted values; tracebacks only in server logs, redacted. |

## Runbooks

- **Lost phone (user):** sign in with a recovery code, then make new codes or ask an administrator to reset
  two-factor. **Lost phone and codes:** an administrator resets two-factor (Security admin › Users or
  `property-check security mfa-reset --email … --note "why"`), checking the person's identity outside the app first.
- **Locked account:** it unlocks itself after `PC_LOCKOUT_MINUTES`, or `property-check security unlock --email … --note "why"`.
- **Suspicious session:** end it, reset the password and two-factor, then review the user's events on
  Security admin › Monitoring.
- **Credential stuffing:** check the source IPs in Monitoring, and lower the sign-in limits or block the IPs at the proxy.

## Known limitations

- **First enrolment:** an official or admin who hasn't enrolled yet can enrol with only their password. If that
  password is stolen first, the attacker can enrol their own device. Mitigation: enrol right after the account is
  created, check `security-audit` for "haven't set it up", and use admin reset. Real mitigation needs an
  out-of-band enrolment code (not built).
- **Alert delivery:** operational alerts, including a count of high-severity security events in the last 15
  minutes, are posted to `PC_ALERT_WEBHOOK_URL` (milestone 5, [DEPLOYMENT.md](DEPLOYMENT.md#health-and-monitoring)).
  No destination is configured yet, and there is no email or pager integration.
- **SAML** is not implemented (see [SSO](#single-sign-on)).
- **No WebAuthn / passkeys** yet; TOTP only.
- **Rate limits** are per app database. A deployment behind a CDN or WAF should add edge limits too.
- **Password reset** is still CLI-only. There is no self-service reset or email.
- **Not externally reviewed:** no penetration test or third-party audit has been done.
