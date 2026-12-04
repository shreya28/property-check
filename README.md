# Property Check

One search across Delhi's land ownership records (DORIS, DLRC) and loan registries
(CERSAI, MCA21). Enter an address, owner, khasra, registration number or CIN and get
one report: who owns the property, its title history, every registered loan, and
warnings where the registries disagree.

**Status: milestones 1 to 4 (core platform, matching validation, privacy governance, security
architecture) on synthetic demo data.** There are no live data feeds yet, the privacy controls have not had
legal review, and there has been no external security review. See [What's not done](#whats-not-done).

## Run it locally

Needs Python 3.11+ and PostgreSQL 14+ (with the `pg_trgm` extension, which ships with PostgreSQL).
On a Mac, [Postgres.app](https://postgresapp.com) is the simplest; its `createdb` and `psql` live in
`/Applications/Postgres.app/Contents/Versions/latest/bin`.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env            # then set PC_COOKIE_SECURE=false for local http
.venv/bin/property-check security new-mfa-key   # put the output in .env as PC_MFA_ENCRYPTION_KEYS=...
createdb property_check
.venv/bin/property-check migrate
.venv/bin/property-check ingest  # loads data/demo
.venv/bin/property-check create-user --email you@example.org --name "Your Name" --role admin
.venv/bin/property-check serve --with-worker   # http://127.0.0.1:8000, plus background syncs
```

Officials and administrators must set up two-factor authentication (any authenticator app) the first
time they sign in. Until they do, they can only reach the Security page.

Data sources are explained in [docs/CONNECTORS.md](docs/CONNECTORS.md): how each connector works,
sync tracking, configuration, adding a source, and the official access still required.
Costs, licences, quotas and privacy rules for every service and tool are in
[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md). All integration settings live in `config/integrations.toml`.
`property-check integrations` checks that configuration; `property-check usage` shows this month's API use.

Roles: `citizen` and `bank` can search and read reports; `official` can also resolve
the review queue; `admin` can view the review queue, the audit log and the privacy dashboard.
There are no default accounts. Every user is created with `create-user`, which asks for the password.
Bank and official users must belong to an organisation (`property-check org create`, then
`create-user … --org "Name"` or `org assign`); officials need a government organisation.
Every search and report view needs a purpose the role may use, and users must acknowledge the
privacy notice first. See [docs/PRIVACY.md](docs/PRIVACY.md).

For local development only, `.venv/bin/python tools/seed_dev_users.py` creates one account
per role with random passwords, links the bank and official accounts to two synthetic
organisations, and appends new accounts to `.dev-accounts.txt` (gitignored, owner-only; existing
entries are never overwritten). It refuses to run while `PC_COOKIE_SECURE` is true.

## Run it with Docker

Needs Docker Desktop (or any Docker engine with Compose v2). Add these lines to `.env` first;
`.env` is gitignored, and `.dockerignore` keeps it out of the image:

```bash
POSTGRES_PASSWORD=<a long random string>
PC_HOST_PORT=8000   # the port on this machine; change it if 8000 is taken
PC_MFA_ENCRYPTION_KEYS=<output of `property-check security new-mfa-key`>
PC_BACKUP_KEY=<output of `property-check backup new-key`>      # only needed for backups
PC_METRICS_TOKEN=<a long random string>                         # optional: protects /metrics
```

Without `PC_MFA_ENCRYPTION_KEYS` nobody can set up two-factor, so officials and administrators can't
get past the Security page. In a real deployment, provide it from a secrets manager instead (see
[docs/SECURITY.md](docs/SECURITY.md#secrets)).

Then:

```bash
docker compose up -d --build                     # database, migrations (one-off), app, background worker
docker compose exec app property-check ingest    # load the demo data
docker compose exec app property-check create-user --email you@example.org --name "Your Name" --role admin
```

Retention rules that archive before redacting need `PC_ARCHIVE_KEY` in `.env` (generate one with
`docker compose exec app property-check privacy archive-key` and keep it in a secrets manager);
archives go to the `archives` volume. Without the key those rules refuse to run.

The app is then on `http://127.0.0.1:<PC_HOST_PORT>`. The database is PostgreSQL 17 on an internal
Docker network and has no published port. `docker compose down` stops everything and keeps the data;
`docker compose down -v` also deletes the volumes. Encrypted backups:
`docker compose run --rm backup property-check backup create`, or run them daily with
`docker compose --profile backup up -d`.

Upgrading from an earlier milestone: the database moved from PostgreSQL 16 (volume `pgdata`) to 17
(volume `pgdata17`), so the stack starts empty; run `ingest` again. The old `property-check_pgdata` volume
holds only synthetic data and can be removed with `docker volume rm property-check_pgdata`.

## Deploy (staging and production)

```bash
cp deploy/staging.env.example deploy/staging.env && chmod 600 deploy/staging.env   # fill every value
deploy/deploy.sh staging <image-tag>      # preflight, backup, migrate, switch, verify, auto-rollback
deploy/rollback.sh staging                # back to the previous release
property-check status                     # workers, sources, backups, alerts, database health
property-check backup create | list | verify | prune | restore
```

Staging runs the production configuration behind a Caddy TLS proxy, with least-privilege database roles,
JSON logs, scheduled encrypted backups and alerts, on synthetic data only. **Production deployment is
disabled** until infrastructure and legal approvals exist. CI (GitHub Actions) runs on every pull request:
lint, tests, migration checks, dependency and secret scans, image build and scan, and a Compose smoke test.
Environments, backups and restore, monitoring, rollback, hosting options, benchmark results and the missing
infrastructure are covered in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Tests

```bash
.venv/bin/pytest
```

The suite runs against a real PostgreSQL database, which it **drops and recreates**.
It refuses to run unless the database name contains `test`. It covers auth (hashing,
lockout, cookies, CSRF), role access, all 12 demo searches, warnings, stable IDs,
review decisions and undo, the append-only audit log, and the connector framework:
pagination, retries, auth failures, schema changes, rejected records, versioned evidence,
incremental and background syncs. Matching tests cover every validation scenario (correct,
incorrect and ambiguous matches, namesakes, Hindi records, conflicting dates, partial khasra,
duplicate loans, missing registration numbers), threshold changes, decision history,
rebuild consistency and a held-out synthetic dataset. Privacy tests cover purpose checks and
refusals, the notice gate, name-search limits, organisation isolation, every admin route by role,
privacy request workflows, documents, erasure, legal holds, retention and encrypted archives, unsafe
policies, the audit-log redaction trigger, append-only and no-delete tables, and policy versioning.
Security tests cover two-factor enrolment and sign-in, wrong and replayed codes, recovery-code reuse,
session listing, revocation, rotation, idle and absolute expiry, rate limits, brute force and credential
stuffing, privilege escalation, unauthorised API access, organisation isolation, CSRF, input validation,
security headers, SSO against a mock OpenID provider (bad signatures, `alg: none`, wrong audience or nonce,
unknown users), `security-audit`, secret loading and log redaction. Operations tests cover the environment
profiles, health, readiness and metrics, HTTPS enforcement, JSON logs without personal data, encrypted backup
create, verify and restore (with tamper and truncation detection) and retention, alerts and heartbeats,
object-storage documents and the migration lock. Backup tests need `pg_dump`/`pg_restore` 17 (on `PATH` or
`PC_PG_BIN_DIR`) and are skipped without them.

`ruff check .` must pass too (CI runs it). `tools/benchmark.py` is a reproducible performance benchmark on
synthetic data (results in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#performance)).

## Matching quality

```bash
property-check evaluate            # precision, recall, F1, coverage, confusion matrix -> reports/
property-check matching diff       # what a threshold change in config/matching.toml would change
property-check matching activate --note "why"
```

Every decision is automatic, human review or unmatched, with stored evidence, algorithm version
and config. Editing `config/matching.toml` changes nothing until it's activated, and every
changed decision is logged. All accuracy figures come from **synthetic data** and are not a
measure of real-world accuracy. See [docs/MATCHING.md](docs/MATCHING.md).

## Privacy governance

```bash
property-check privacy show                      # the policy in force
property-check privacy diff                      # what config/privacy.toml would change
property-check privacy activate --note "why"     # make it the new version (audited)
property-check privacy retention                 # preview; add --execute --note "why" to apply
property-check privacy archive-key               # key for encrypted retention archives
property-check org list | create | assign        # organisations
```

Purposes, name-search limits, retention, the privacy notice and response times are versioned in
the database; administrators can also change them on **Privacy admin**. Every user has a **Privacy**
tab (notice, their own data, requests). Retention never touches official source records or review
decisions, and the audit log stays append-only apart from a narrow, trigger-checked redaction.
This is **not** a legal certification: periods, legal bases and the notice are placeholders that
need counsel. Full details and the open legal questions are in [docs/PRIVACY.md](docs/PRIVACY.md).

## Security

```bash
property-check security-audit [--online]        # configuration, dependencies (pip-audit), database checks
property-check security new-mfa-key | rotate-mfa-keys
property-check security mfa-reset | unlock | revoke-sessions --email … --note "why"
property-check security sessions [--email …]
```

Two-factor (TOTP with recovery codes) is required for officials and administrators. Sessions rotate,
time out when idle, and can be listed and ended from the **Security** tab. Sign-in, search, report and
write requests are rate-limited per IP and per account. Security events (failed and suspicious sign-ins,
unusual search, privilege changes, denied access, abuse) are recorded in the audit log and shown on
**Security admin**. SSO (OIDC / OAuth2) is built but off: no identity provider is configured. With
`PC_ENVIRONMENT=staging` or `production` the app refuses to start with unsafe settings. Details, rotation procedures
and the OWASP review are in [docs/SECURITY.md](docs/SECURITY.md).

## How it fits together

```
sources (CSV today)  ->  connectors  ->  sync  ->  source_records   (every version kept; DB trigger
                         (CSV / API)     (validate,                 blocks edits and deletes)
                                          track runs)
                                              |
review_decisions  ------------------------>  recompute()  ->  properties, record_links,
                                              (matching engine)    flags, property_parties
                                                                   (derived, rebuilt each time)
                                              |
                                         FastAPI  ->  web UI
                                              |
                                         audit_log (append-only, enforced by a DB trigger)
```

| Path | What |
|---|---|
| `src/property_check/matching/` | Record linkage engine: normalisation, matching, evidence, loan dedupe, warnings; `config.py` loads thresholds |
| `src/property_check/evaluation.py` | Scores matching against a labelled answer key (`property-check evaluate`) |
| `config/matching.toml` | Proposed matching thresholds; the database holds the activated ones |
| `src/property_check/connectors/` | Connector interface, CSV and HTTP adapters, schemas, registry, one module per source |
| `src/property_check/sync.py` | Transactional syncs, schema-change blocking, retries, background worker, source status |
| `src/property_check/pipeline.py` | Ingest and recompute, inside one transaction under an advisory lock |
| `src/property_check/auth.py` | Argon2id passwords, DB-backed sessions (rotation, expiry, revocation), CSRF, lockout, roles |
| `src/property_check/mfa.py`, `security_api.py` | Two-factor, session management, security admin, SSO routes |
| `src/property_check/ratelimit.py`, `security.py` | Rate limits and security-event detection |
| `src/property_check/sso.py`, `config/sso.toml` | OIDC / OAuth2 single sign-on (off by default) |
| `src/property_check/secretstore.py`, `logsafe.py`, `secaudit.py` | Secret loading, log redaction, `security-audit` |
| `src/property_check/api.py` | HTTP API, security headers, static UI |
| `src/property_check/search.py` | Search via PostgreSQL (`pg_trgm` shortlist, engine rules decide) |
| `src/property_check/governance.py` | Data inventory, versioned privacy policy, purpose and access checks |
| `src/property_check/retention.py` | Retention preview and runs, legal holds, encrypted archives |
| `src/property_check/privacy.py`, `privacy_api.py` | Privacy requests, erasure, incidents, access review, organisations |
| `config/privacy.toml` | Proposed privacy policy; the database holds the activated one |
| `migrations/` | Alembic migrations |
| `data/demo/` | Synthetic dataset, answer key and demo scenarios |

### Security decisions
- **Passwords:** Argon2id. Sessions are random 256-bit tokens; the database stores only a SHA-256 of each.
- **Cookies and CSRF:** cookies are `HttpOnly`, `SameSite=Strict`, and `Secure` unless `PC_COOKIE_SECURE=false`. Every POST also needs the session's CSRF token.
- **Lockout and rate limits:** an account locks for 15 minutes after 5 failed logins (both configurable); sign-ins, two-factor codes, searches, reports and writes are also rate-limited per IP and per account.
- **Two-factor and sessions:** TOTP for officials and admins, single-use hashed recovery codes, encrypted TOTP secrets; sessions rotate every 15 minutes, end after 30 idle minutes or 8 hours (4 for officials and admins), and can be revoked. See [docs/SECURITY.md](docs/SECURITY.md).
- **Purpose and audit:** every search and report view requires a purpose allowed for the user's role and organisation, and is written to `audit_log` with the user, role, organisation, purpose and IP; refusals are logged too. The database rejects DELETE and TRUNCATE on that table, and every UPDATE except a retention or erasure redaction of search, report and sign-in entries. Reading the audit log is itself audited.
- **Review safety:** an invalid review decision is rolled back whole, so no partial state is left behind.
- **No secrets in code or logs:** secrets come from the environment, `*_FILE` files or a secrets directory (`.env.example`), and log output masks them.

## What's not done
- **Live data:** the connector framework is ready, but there is no official access to DORIS, DLRC, CERSAI or MCA21 yet, so every source still runs on CSV. See [docs/CONNECTORS.md](docs/CONNECTORS.md#7-external-permissions-still-required).
- **Scale:** the full recompute on each change is fine for the demo (well under a second) but not for city-scale data. It needs incremental, per-property recompute.
- **Real-world accuracy:** matching has only been measured on synthetic data. A labelled, anonymised sample of
  real records is needed before automatic links can be trusted (see [docs/MATCHING.md](docs/MATCHING.md)).
- **Language:** Devanagari names and addresses are transliterated locally for matching (reports keep the original
  script), but the result is approximate and not validated on real records. OCR for scanned deeds is built (Tesseract, local) but not
  yet installed or tested on real scans.
- **Coverage:** no court cases, property-tax dues, DDA lease status or ULPIN.
- **Accounts:** no self-service password reset; users are still created from the CLI. Single sign-on is built but no identity provider is configured, and SAML isn't implemented. No passkeys (TOTP only).
- **Security:** no external penetration test or audit. Security events are recorded and shown on the dashboard but not sent to email or a pager. See [docs/SECURITY.md](docs/SECURITY.md#known-limitations).
- **Privacy, legal:** the privacy controls are built but every period, legal basis and the notice text are placeholders. No grievance officer is appointed, and people who aren't users (owners) have no request channel yet. See [docs/PRIVACY.md](docs/PRIVACY.md#unresolved-legal-prerequisites).
- **Retention:** no retention or archiving policy for `audit_log` yet. It holds search terms, which can be personal data under the DPDP Act, 2023.
- **Hosting:** the deployment tooling is built and tested on one machine, but no hosting account, domain, managed database, secrets manager or monitoring service exists yet, and GitHub Actions hasn't run (it needs a push). Production deployment stays disabled until approvals are recorded. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#outstanding-infrastructure).
