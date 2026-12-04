# Property Check

One search across Delhi's land ownership records (DORIS, DLRC) and loan registries
(CERSAI, MCA21). Enter an address, owner, khasra, registration number or CIN and get
one report: who owns the property, its title history, every registered loan, and
warnings where the registries disagree.

**Status: milestones 1 to 3 (core platform, matching validation, privacy governance) on
synthetic demo data.** There are no live data feeds yet, and the privacy controls have not had
legal review. See [What's not done](#whats-not-done).

## Run it locally

Needs Python 3.11+ and PostgreSQL 14+ (with the `pg_trgm` extension, which ships with PostgreSQL).
On a Mac, [Postgres.app](https://postgresapp.com) is the simplest; its `createdb` and `psql` live in
`/Applications/Postgres.app/Contents/Versions/latest/bin`.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env            # then set PC_COOKIE_SECURE=false for local http
createdb property_check
.venv/bin/property-check migrate
.venv/bin/property-check ingest  # loads data/demo
.venv/bin/property-check create-user --email you@example.org --name "Your Name" --role admin
.venv/bin/property-check serve --with-worker   # http://127.0.0.1:8000, plus background syncs
```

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

Needs Docker Desktop (or any Docker engine with Compose v2). Add these two lines to `.env` first;
`.env` is gitignored, and `.dockerignore` keeps it out of the image:

```bash
POSTGRES_PASSWORD=<a long random string>
PC_HOST_PORT=8000   # the port on this machine; change it if 8000 is taken
```

Then:

```bash
docker compose up -d --build                     # app (runs migrations) + background sync worker
docker compose exec app property-check ingest    # load the demo data
docker compose exec app property-check create-user --email you@example.org --name "Your Name" --role admin
```

Retention rules that archive before redacting need `PC_ARCHIVE_KEY` in `.env` (generate one with
`docker compose exec app property-check privacy archive-key` and keep it in a secrets manager);
archives go to the `archives` volume. Without the key those rules refuse to run.

The app is then on `http://127.0.0.1:<PC_HOST_PORT>`. `docker compose down` stops it and keeps the
data; `docker compose down -v` also deletes the database volume.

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
| `src/property_check/auth.py` | Argon2id passwords, DB-backed sessions, CSRF, lockout, roles |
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
- **Lockout:** an account locks for 15 minutes after 5 failed logins (both configurable).
- **Purpose and audit:** every search and report view requires a purpose allowed for the user's role and organisation, and is written to `audit_log` with the user, role, organisation, purpose and IP; refusals are logged too. The database rejects DELETE and TRUNCATE on that table, and every UPDATE except a retention or erasure redaction of search, report and sign-in entries. Reading the audit log is itself audited.
- **Review safety:** an invalid review decision is rolled back whole, so no partial state is left behind.
- **No secrets in code:** configuration comes only from environment variables (`.env.example`).

## What's not done
- **Live data:** the connector framework is ready, but there is no official access to DORIS, DLRC, CERSAI or MCA21 yet, so every source still runs on CSV. See [docs/CONNECTORS.md](docs/CONNECTORS.md#7-external-permissions-still-required).
- **Scale:** the full recompute on each change is fine for the demo (well under a second) but not for city-scale data. It needs incremental, per-property recompute.
- **Real-world accuracy:** matching has only been measured on synthetic data. A labelled, anonymised sample of
  real records is needed before automatic links can be trusted (see [docs/MATCHING.md](docs/MATCHING.md)).
- **Language:** Devanagari names and addresses are transliterated locally for matching (reports keep the original
  script), but the result is approximate and not validated on real records. OCR for scanned deeds is built (Tesseract, local) but not
  yet installed or tested on real scans.
- **Coverage:** no court cases, property-tax dues, DDA lease status or ULPIN.
- **Accounts:** no self-service password reset or admin user screens (users come from the CLI), no single sign-on, no two-factor login.
- **Privacy, legal:** the privacy controls are built but every period, legal basis and the notice text are placeholders. No grievance officer is appointed, and people who aren't users (owners) have no request channel yet. See [docs/PRIVACY.md](docs/PRIVACY.md#unresolved-legal-prerequisites).
- **Rate limiting:** only per-account lockout. Per-IP rate limiting belongs in front of the app.
- **Retention:** no retention or archiving policy for `audit_log` yet. It holds search terms, which can be personal data under the DPDP Act, 2023.
- **TLS:** the Docker stack serves plain HTTP on 127.0.0.1. Any shared deployment needs TLS in front of it and `PC_COOKIE_SECURE=true`.
