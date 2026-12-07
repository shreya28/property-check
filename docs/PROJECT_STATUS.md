# Property Check: project status and path to a live product

*Written 4 December 2026 as a handover brief. Everything under "What has been done" was built and
checked; everything under "What has to be improved" is open work.*

---

## 1. What the product is

**Problem (Delhi, problem statement 3).** To check one property in Delhi today, a buyer, bank,
lawyer or official has to search four separate government portals:

| Portal | Holds | Searched by |
|---|---|---|
| DORIS | Registered deeds (mostly urban) | Registration number, party name |
| DLRC | Rural land records (Record of Rights) | Village + khasra number |
| CERSAI | Loans secured by banks and lenders | Borrower or asset |
| MCA21 | Loans (charges) taken by companies | Company CIN |

They share no common property ID, return different formats, and nothing links them. So fraud
patterns (a property sold twice, or sold while a loan is still open) go unnoticed until too late.

**Product.** One search box. Enter any one detail (address, owner, khasra, registration number
or company CIN) and get one report: current owner, chain of title, every registered loan, and
plain-language warnings where the registries disagree.

**Users:** citizens and buyers, banks and lenders, government officials, and administrators.

**Principles:**
- **Read-only.** It sits on top of the official registries. It never changes a government record and never decides legal ownership.
- **Unclear cases go to a person.** Vague records are never auto-linked; an official reviews them.
- **Every search is accountable.** Each one needs a stated purpose and is logged, in line with India's DPDP Act, 2023.
- **Honest about limits.** Every report says what it does not cover.

---

## 2. What has been done

### 2.1 Working software (milestone 1, "core platform")

**Stack:** Python 3.13, FastAPI, PostgreSQL 17 (with `pg_trgm`), SQLAlchemy 2, Alembic, Argon2id
(`argon2-cffi`), and a plain HTML/CSS/JS frontend with no build step. Docker Compose runs it locally.
About 1,750 lines of application code.

**Pipeline:**
```
sources (CSV today) -> connectors -> source_records (raw, never rewritten)
review_decisions ------------------> recompute() via the matching engine
                                        -> properties, record_links, flags, property_parties (derived)
FastAPI API -> web UI
audit_log (append-only, enforced by a database trigger)
```

**Matching engine (record linkage):**
- **Normalising** names and addresses: `Sec-12` and `Sector 12`, `H.No. B 214` and `B-214`, `Kr.` and `Kumar`. A sound-alike key treats spellings like Sharma/Sarma and Kapoor/Kapur as the same; honorifics and "S/o father's name" are stripped.
- **Linking** each loan record to a property using two signals: how well the address matches, and whether the borrower owned that property on the date the loan was created.
- **Deciding** each link as automatic, needs review, or unmatched. Vague or ambiguous records are never auto-linked.
- **Merging** a loan filed in both CERSAI and MCA21 into one.
- **Six warnings:** owner mismatch between the deed and the land record; a plot sold out of a khasra; a sale while the seller's loan was open; more than one active loan; CERSAI and MCA21 disagreeing on a loan amount; a loan filed with MCA21 but not CERSAI.
- **Stable public IDs** (`P-000123`), so the same property keeps its ID across rebuilds.

**Search:**
- Works by address, owner or company name, khasra, DORIS registration number, or CIN.
- Fuzzy name search: PostgreSQL trigram similarity picks candidates, then the engine's name rules decide.

**Report:** a verdict line, key facts, warnings, ownership per deed and per land record side by
side, the chain of title, a loans table showing which registry filed each loan, how each record
was linked and with what confidence, and a coverage disclaimer. It can be printed or saved as a PDF.

**Review queue (officials):** confirm a suggested link, pick between candidate properties, link
by property ID, reject, or undo, with an optional note. Every decision is stored and replayed on
each rebuild, and an invalid decision is rolled back without changing anything.

**Security and privacy:**
- Argon2id password hashing. Sessions are random 256-bit tokens, and only a SHA-256 of each is stored.
- Cookies are `HttpOnly` and `SameSite=Strict`, and `Secure` is configurable. Every POST needs a CSRF token.
- Accounts lock after 5 failed logins. Login errors are generic, with timing equalised so they don't reveal which emails exist.
- Roles: `citizen` and `bank` (search and reports), `official` (plus resolving the review queue), `admin` (plus reading the audit log).
- A stated purpose is required for every search and report view. Every sign-in, search, report view and review decision goes to `audit_log`, and a database trigger blocks UPDATE, DELETE and TRUNCATE on it.
- Security headers: CSP, X-Frame-Options DENY, nosniff, no-referrer, no-store. No stack traces are sent to clients.
- Configuration comes only from environment variables; there are no secrets in code, and `.dockerignore` keeps `.env` out of images.

**Operations:**
- **Command line:** `migrate`, `ingest`, `create-user` (prompts for the password; minimum 12 characters), `serve`.
- **Dev accounts:** a seed script creates one account per role, with passwords saved to a gitignored file.
- **Docker:** Compose runs PostgreSQL plus the app, with a healthcheck and a configurable host port.

### 2.2 Verification evidence
- **Tests:** 41 automated tests pass against a real PostgreSQL database. They cover auth (hashing, lockout, cookies, CSRF), access for every role, all 12 demo searches, warnings, stable IDs, review decisions and undo, the append-only audit log, and matching accuracy against an answer key. The tests were also mutation-checked: disabling CSRF, the role checks or the audit trigger made the matching tests fail.
- **Accuracy:** on the synthetic dataset, 304/304 automatic links were correct, 10/10 planted warnings were caught with no false alarms, 12/12 demo searches were correct, and every review or unmatched record was kept out of automatic linking.
- **End to end:** checked in a browser for all four roles, both natively on PostgreSQL and inside Docker.

### 2.3 Data
- **What it runs on:** a synthetic Delhi dataset of 163 properties and 314 source records across the four registries, with deliberate mess: spelling variants, abbreviated addresses, people with the same name, vague records, an orphan record, and pre-2011 loans missing from CERSAI.
- **Answer key and demo:** an answer key for scoring, and 13 scripted demo scenarios.
- **Synthetic only:** no real personal data has been used anywhere.

### 2.4 Pitch
A 13-slide deck with speaker notes covering the problem, solution, architecture, report, matching,
warnings, trust and privacy, evidence and roadmap. It still has `[CONFIRM]` placeholders: team
name, hackathon name, one sourced statistic, the ask, and a contact.

---

### 2.5 Later milestones (4 December 2026)
Sections 2.1 to 2.3 describe milestone 1. Since then:
- **Connector framework:** see `docs/CONNECTORS.md`.
  - Versioned, immutable source records.
  - Transactional syncs with schema-change blocking, retries and a background worker.
  - An admin Sources page.
  - Still CSV only; no official access exists.
- **Cost-efficient integration layer:** see `docs/INTEGRATIONS.md`.
  - Central `config/integrations.toml`.
  - Authorised API mode only with an authorisation reference.
  - Paid-usage approval, quotas, budgets and usage tracking.
  - Local open-source transliteration, OCR and PDF text.
- **Matching validation (Milestone 2):** see `docs/MATCHING.md`.
  - **Engine 2.0.0:** three outcomes (automatic, human review, unmatched), plus `rejected` for invalid records. Stricter rules:
    - ownership on the loan date;
    - PIN conflicts;
    - addresses pointing at someone else's property;
    - incomplete addresses;
    - partial khasra numbers;
    - a new `ownership_date_conflict` warning.
  - **Evidence:** structured evidence stored for every decision and shown in the UI.
  - **Versioned thresholds:** stored in the database. Editing the config file changes nothing until it's activated. Every changed decision goes to an append-only history with its cause.
  - **Evaluation:** `property-check evaluate` scores precision, recall, F1, coverage, the confusion matrix, warnings, loan de-duplication and scenarios against the answer key.
  - **Synthetic data:** expanded with 13 new hard scenarios.
  - **Results (synthetic only):** 100% precision and recall on the demo set and three held-out synthetic sets. That proves consistency, not real-world accuracy.
  - **Tests:** 161 pass.
- **Privacy governance (Milestone 3):** see `docs/PRIVACY.md`.
  - **Data inventory:** eleven categories with classifications and hard limits on what retention may do to each. Source records and review decisions can only be retained.
  - **Purpose limitation:** a versioned policy in the database. Each purpose lists the roles and organisation kinds that may use it, and whether it allows name search and needs a reference. Every search and report view is checked, and refusals are audited with a reason code. Admins can only search against an open privacy case.
  - **Access control:** organisations (bank, government and others) that can be suspended. Bank and official users must belong to one, and officials need a government organisation to review. Citizens can't search by name. Name searches have a daily limit.
  - **Privacy notice:** versioned, and acknowledgement is required before searching.
  - **Retention:** configurable per category. Preview and confirmed runs, legal holds, Fernet-encrypted archives, a 30-day floor, and review-due counts for retained records. The audit log trigger allows only a narrow redaction.
  - **Privacy requests:** access, correction, erasure and grievance, with due dates, an append-only history and documents. Erasure pseudonymises the account. Corrections to registry data are referred to the source department, never applied.
  - **Incidents, access review and audit:** an incident register with a Board-report deadline flag, and per-user access review with sign-off. Admin dashboard and audit filters; reading the audit log is audited.
  - **Tests:** 242 pass (161 earlier, one tightened, plus 81 new).
  - **Not a legal certification:** every period, legal basis and the notice text need counsel.
- **Security architecture (Milestone 4):** see `docs/SECURITY.md`.
  - **Two-factor:** TOTP with a locally rendered QR code, ten single-use hashed recovery codes, secrets encrypted with rotatable Fernet keys, replay protection. Required for officials and admins (configurable). Un-enrolled privileged users get a restricted session that can only set it up. Privilege changes need a two-factor session.
  - **Sessions:** hashed tokens rotated every 15 minutes, 30-minute idle timeout, 8-hour lifetime (4 for officials and admins), at most 5 per user. Users can list and end their sessions and see sign-in history. Browser or IP changes mid-session are flagged.
  - **API protection:** per-IP and per-account limits on sign-in, two-factor, search, reports and writes (PostgreSQL counters, 429 with Retry-After). Brute-force and credential-stuffing detection, body and query-size limits, strict request schemas, extra security headers and HSTS over HTTPS. CORS is off by default.
  - **SSO:** OIDC / OAuth2 with PKCE and full ID-token checks. Off by default, and no provider is configured. Never creates accounts. SAML is not implemented.
  - **Secrets and logs:** secrets from the environment, `*_FILE` or a secrets directory. Log redaction. Production refuses to start with unsafe settings.
  - **Monitoring:** security events with severity in the append-only audit log, and a Security admin dashboard (monitoring, users, sessions).
  - **`property-check security-audit`:** configuration, dependencies (pip-audit) and database checks; never prints secret values.
  - **Tests:** 327 pass (242 earlier plus 85 new). pip-audit found no known vulnerabilities in the installed packages (4 December 2026).
  - **Not externally reviewed:** no penetration test yet. Alerts aren't sent anywhere. First-time two-factor enrolment relies on the password alone (see `docs/SECURITY.md`).
- **Production hosting and DevOps (Milestone 5):** see `docs/DEPLOYMENT.md`.
  - **Environments:** development, testing, staging and production profiles (committed, no secrets). Settings are validated at start-up. Staging and production never read `.env`, require HTTPS and refuse to start with unsafe settings. Production also needs an approval reference and refuses demo data.
  - **Containers:** a hardened multi-stage image (non-root, read-only, no secrets). Compose services:
    - PostgreSQL 17 on an internal network, never published;
    - a one-off migration container;
    - app, worker and scheduled-backup containers;
    - a Caddy TLS proxy for staging and production.
    Least-privilege database roles: schema owner, app and backup.
  - **Database:** connection pooling with timeouts, PgBouncer support, slow-statement metrics. Migrations take an advisory lock and are expand-only, so an older release runs on a newer schema.
  - **Backups:** encrypted, checksummed `pg_dump` backups, run daily with retention. `verify` restores into a scratch database. `restore` works only into an empty one. PITR is documented, through managed PostgreSQL or pgBackRest/WAL-G.
  - **Deployments:** `deploy/deploy.sh` (lock, preflight, backup, migrate, switch, verify, automatic rollback) and `deploy/rollback.sh` (previous release, or a full restore that keeps the old database).
  - **Monitoring:** JSON logs with route templates and no personal data, `/healthz`, `/readyz`, token-protected Prometheus `/metrics`, worker heartbeats, de-duplicated alerts to a webhook, optional scrubbed error tracking.
  - **CI/CD:** GitHub Actions. Every pull request runs lint, tests, migration checks, a dependency audit, a secret scan, the image build, a Trivy scan and a Compose smoke test. On `main`, image publishing and staging deployment are behind repository variables. Production deployment is manual, needs reviewers and is disabled.
  - **Benchmark:** `tools/benchmark.py`, a reproducible run on synthetic data. Results on a development laptop are in `docs/DEPLOYMENT.md`; they are not production capacity.
  - **Tests:** 358 pass (327 earlier plus 31 new). Staging was deployed, updated, deliberately broken (rolled back automatically) and restored from backup on the development machine. GitHub Actions has not run yet: it needs a push.
  - **No infrastructure exists yet:** no hosting account, domain, managed database, secrets manager or monitoring service (list in `docs/DEPLOYMENT.md`).

## 3. What has to be improved to become a live, useful product

Ordered by what blocks real users first.

### P0: blockers for any real use
1. **Real data access.** There is no live connection to DORIS, DLRC, CERSAI or MCA21; only CSV connectors exist. Going live needs data-sharing agreements or official APIs/exports, plus a connector per source behind the existing interface (incremental sync, retries, schema-drift detection, source freshness shown on reports).
   - Unknowns to confirm: whether each portal offers an API, how CERSAI's paid search would work at volume, and whether the public MCA21 index exposes property details.
2. **Validation on real records.** The 100% accuracy is on data we generated, so it proves little. The evaluation framework, answer-key format and versioned thresholds now exist (`docs/MATCHING.md`). What's missing is an authorised, anonymised real sample labelled in the same format. Then measure, tune with `matching diff` and `activate`, and gate releases on `evaluate --min-precision`. Never auto-link without measured precision.
3. **Legal and compliance.** The privacy controls now exist (Milestone 3, `docs/PRIVACY.md`), but their settings are placeholders: legal basis per activity, retention periods, notice text, response and breach timelines, grievance officer appointment, identity verification for requests, and data processing agreements all need counsel (full list in `docs/PRIVACY.md`). The terms must say the report is not legal title verification. Decide who may search whom: should a citizen be able to search any person's name, or only a property? Secure the Revenue Department's agreement on use.
4. **Production security.** Two-factor, session controls, rate limiting, secrets loading and dependency scanning are built (Milestone 4, `docs/SECURITY.md`), and a TLS proxy with HTTPS enforcement exists for staging and production (Milestone 5). Still needed: a real domain and certificate, real identity-provider details for government and bank SSO, a secrets manager in the hosting environment, alert delivery for security events, bot protection at the edge, and a third-party penetration test.
5. **Hosting.** The deployment tooling, environment separation, backups, CI/CD and monitoring hooks are built (Milestone 5, `docs/DEPLOYMENT.md`). Still needed: a hosting account and environment in India (data residency to confirm), managed PostgreSQL with tested point-in-time restore, off-host backup storage, a secrets manager, a monitoring stack with an alert destination, and the production approvals.

### P1: needed for real scale and usefulness
6. **Scale.** Today every review decision rebuilds the whole database. Change to incremental recompute per affected property, a background job queue, and a search index such as OpenSearch for millions of records. Load-test.
7. **Indian-language support.** Hindi and Devanagari names and addresses, transliteration between scripts, and text recognition for scanned older deeds.
8. **Wider coverage.** Court cases (e-Courts, DRT), property-tax dues (MCD), DDA lease and freehold status, ULPIN (Bhu-Aadhaar) as a common key, and registered rent agreements.
9. **Account management.** Admin screens for users, invitations, password reset by email, organisation accounts for banks with seats, and access reviews.
10. **Review-queue tools.** Assignment, two-person approval for high-value links, a queue-age service level, and bulk actions.

### P2: product polish and growth
11. **Report quality:** a printable certified-style PDF with a timestamp and data-freshness stamp; alerts when a watched property changes; an API for banks' loan systems.
12. **Accessibility and devices:** a WCAG 2.1 AA audit, a mobile-first layout check, and Hindi user-interface text.
13. **Pricing and operations:** a free tier for citizens and paid bank or enterprise access are possibilities, **not decided**; a support process; analytics that respect privacy.
14. **Audit-log lifecycle:** retention, archiving and admin search are done (Milestone 3); export is not.

---

## 4. Open decisions (for the team, not for a coding tool)
- Who is the first customer to pilot with: a bank, a sub-registrar office, or citizens?
- Which data source comes first, and through what agreement?
- Where it is hosted, and data-residency requirements.
- The legal entity that operates it and owns the data agreements.
- Whether name search is allowed for citizens at all, given privacy. It is off for citizens today; it is one line in `config/privacy.toml`.

---

## 5. Instructions for the assistant reading this

Use this brief to write a **sequence of implementation prompts for a coding agent**, one prompt
per milestone, in the P0 → P1 → P2 order above. For each prompt:
- **Goal and scope:** what's in and what's out.
- **Code areas affected:** the modules in section 2.1 it touches.
- **Acceptance criteria and tests:** concrete and checkable, plus how to verify in a browser or with the API.
- **Security and DPDP:** the considerations specific to that milestone.
- **Ground rules:**
  - Never invent real data, customers or metrics.
  - Use only synthetic or properly anonymised data in development.
  - Keep the read-only, human-in-the-loop and audit-everything principles.

Where a milestone depends on an external agreement (data access, legal), write the prompt for the
engineering part and list the non-engineering prerequisites separately, rather than assuming
they are done.
