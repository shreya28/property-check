# Privacy governance (Milestone 3)

Property Check shows registry records that name property owners and borrowers. It also records who searched for what. This document covers how the platform governs that personal data:

- what it holds
- why each search is allowed
- how long data is kept
- how people use their rights
- how incidents and access are reviewed

**This is not legal certification.** The design was written with reference to India's Digital Personal Data Protection Act, 2023 (DPDP Act) and the DPDP Rules, 2025, but nobody with legal authority has reviewed it. Every period, response time and legal basis in `config/privacy.toml` is a placeholder marked `LEGAL REVIEW`. The [legal prerequisites](#unresolved-legal-prerequisites) at the end must be settled before production use. All data in this repository is synthetic.

## How it fits together

| Piece | Where | What it does |
|---|---|---|
| Data inventory | `governance.py` `CATEGORIES` (code) | Eleven data categories, each with:<ul><li>a classification</li><li>where it is stored</li><li>the retention actions that are ever allowed for it</li></ul> |
| Privacy policy | `config/privacy.toml` proposes it; `governance_policies` holds the version in force | Purposes, name-search limits, retention rules, the notice, response times and the record of processing activities |
| Purpose checks | `governance.check_access` | Runs on every search and every report view |
| Retention | `retention.py` | Preview or apply the rules; legal holds; encrypted archives |
| Requests, incidents, holds, access review | `privacy.py`, `privacy_api.py` | The workflows behind the dashboard |
| UI | `web/privacy.js` | **Privacy** tab (every user) and **Privacy admin** tab (administrators) |
| CLI | `property-check privacy …`, `property-check org …` | Policy, retention, archive keys, organisations |
| Schema | migration `0005_privacy_governance.py` | Tables, triggers |

## 1. Data inventory and classification

Classifications:

- `personal`: data about identifiable users.
- `personal_third_party`: owners and borrowers who are not users.
- `restricted`: security and compliance records.
- `internal`.

| Category | Classification | Stored in | Retention actions ever allowed |
|---|---|---|---|
| User accounts | personal | `users` | Retain. Changed only by correction or erasure. |
| Search history | personal | `audit_log` (`search`, `search_denied`) | Retain, redact, or archive then redact |
| Report access history | personal | `audit_log` (`view_report`, `report_denied`) | Retain, redact, or archive then redact |
| Authentication and security events | personal | `audit_log` (`login`, `login_failed`, `logout`, and since milestone 4 the personal security events: failed two-factor codes, recovery-code use, SSO sign-ins and failures, suspicious sessions, rate limiting, unusual search, lockouts; see [SECURITY.md](SECURITY.md#security-monitoring)) | Retain, redact, or archive then redact. Administrative security actions (role changes, two-factor resets, session revocations) are never redacted. |
| Administrative audit trail | restricted | `audit_log` (every other action) | Retain only |
| Imported source records | personal_third_party | `source_records` | Retain only. Official records; a trigger blocks changes. |
| Derived matching records | personal_third_party | `properties`, `property_parties`, `record_links`, `flags`, `match_decision_history` | Retain only. Rebuilt from sources. |
| Review decisions | restricted | `review_decisions` | Retain only |
| Privacy requests | personal | `privacy_requests` and events | Retain only |
| Uploaded documents | personal | `uploaded_documents` | Retain, delete, or archive then delete |
| Privacy incidents | restricted | `privacy_incidents` and events | Retain only |

These limits are code, not configuration. If a policy tries to redact source records or delete review decisions, it is rejected with an explanation, so a configuration mistake can't destroy legally required records. The dashboard's **Overview** shows live record counts per category and the record of processing activities.

## 2. Purpose limitation

Every search **and** every report view must name a purpose that the user's role, and where required their organisation's kind, may use. Shipped purposes:

| Key | Label | Roles | Organisation kind | Name search |
|---|---|---|---|---|
| `purchase` | Property due diligence | citizen, bank | any | no |
| `loan` | Bank lending verification | bank | bank | yes |
| `legal` | Legal verification | citizen, bank, official | any | yes (but citizens can't search names at all; see 5) |
| `verification` | Government administration | official | government | yes |
| `support` | Platform support | admin | any | yes; needs an **open** `PR-…` or `PI-…` reference |

Administrators can add further approved purposes (the "other approved purposes" in the brief) as new policy versions. Policy validation stops any purpose from giving administrators free search: an admin purpose must require an open privacy request or incident as its reference.

A purpose can require a reference, such as a loan file or case number. References are validated (3 to 64 characters from a safe set) and stored with the audit entry. Refused attempts are audited as `search_denied` or `report_denied` with a stable reason code (also sent in the `X-Denial-Code` response header). They feed the access review.

The search page offers each user only the purposes they may use, shows the purpose's description, and asks for a reference when one is needed.

## 3. Privacy notice

The notice text and version are part of the policy. While `notice_require_acknowledgement` is on, a user cannot search or open reports until they have acknowledged the **current** version: the API returns 428 and the UI shows the notice first. Acknowledgements are append-only (`notice_acknowledgements`). Changing `notice_version` makes everyone acknowledge again.

## 4. Retention

How a run works:

- **Preview** (dashboard, or `property-check privacy retention`) counts what each rule would do now and changes nothing.
- **Execute** needs a reason and an explicit confirmation (`--execute --note` on the CLI). It runs in one transaction, so a failure changes nothing.
- Every run, preview or execute, is stored in `retention_runs` and audited.

What each action does:

| Action | Effect |
|---|---|
| `redact` | Blanks `query`, `outcome`, `client_ip`, and the `reference` in `details`, of search, report-access and sign-in entries older than the period. Who, when, role, organisation, purpose and action stay, so the audit trail still shows that the event happened. |
| `archive_redact` / `archive_delete` | First writes the rows to a file encrypted with Fernet (AES-128-CBC plus HMAC-SHA256) in `PC_ARCHIVE_DIR`, with file mode 0600. The run's result records the file's SHA-256. Without `PC_ARCHIVE_KEY` these rules refuse to run and nothing is changed. Read an archive with `property-check privacy read-archive FILE`. |
| `delete` | Uploaded documents only, counted from when their request closed. |
| `retain` | Never changed. Records past the review date are counted as "due for legal review" for a person to decide with counsel. |

The audit log stays append-only. Migration 0005 replaced its trigger with one that refuses every UPDATE except the redaction above, and only when all of these hold:

- the transaction has declared a retention or erasure run (`pc.redaction`);
- the entry is a search, report-access or sign-in entry (administrative entries can never be redacted);
- every other column is unchanged;
- `details` only loses keys;
- the entry has not been redacted before.

DELETE and TRUNCATE are still refused. This guards against application mistakes, not against a database owner who can drop triggers.

**Legal holds** can cover one user or a whole category. They stop retention and erasure from touching the held records until an administrator releases the hold with a reason. Held records are reported as "held back".

A safety floor stops any redact or delete period from being shorter than 30 days.

## 5. Access control

| Role | Can do |
|---|---|
| Citizen | Search by property identifiers (address, khasra, registration number, CIN) for due diligence or legal verification. Cannot search by a person's name. |
| Bank | Must belong to an **active** organisation. Lending verification only if that organisation is a bank. |
| Official | Must belong to an **active government** organisation, to search for government administration, to see the review queue and to decide review items. |
| Admin | No ordinary searches. Uses the `support` purpose tied to an open case. |

**Name searches** (the most privacy-sensitive kind, because they find everything linked to a person):

- allowed only for roles in `[name_search].roles` (bank, official, admin) and for purposes with `name_search = true`;
- limited to `daily_limit` per user per rolling 24 hours (50 shipped);
- can be made to require a reference.

**Organisations:**

- They have a kind (`bank`, `government`, `law_firm`, `platform`, `other`) and can be suspended, which stops all their users at once.
- Admins manage them in the dashboard or with `property-check org`.
- Assigning a user to an organisation is kind-checked; for example, an official can't join a bank.
- Migration 0005 does **not** link existing bank or official users to anything, so they can't search until an administrator links them (secure default).

**Isolation:**

- A privacy request, its documents and its history are visible only to the requester and to administrators. Everyone else, including colleagues in the same organisation, gets the same 404 as for a request that doesn't exist.
- "My data" returns only the caller's own activity.
- Audit entries record the user's organisation.

## 6. Privacy requests

Any signed-in user can open an **access**, **correction**, **erasure** or **grievance** request (at most 10 open at once). Each gets:

- a `PR-000123` reference;
- a due date (`request_response_days`, 30 shipped);
- an append-only event history.

Workflow:

- Requesters can reply, attach documents (PDF, PNG or JPEG up to 5 MB, five per request) and withdraw.
- Each document's type is decided from its content, not its name.
- Downloads are sent as attachments and are audited.
- Administrators move requests through `submitted → in_progress ⇄ awaiting_requester → resolved | rejected`. They add notes, which can be internal and hidden from the requester. Closing needs an outcome code for the request type, and overdue requests are flagged.

How each request type is handled:

- **Access:** the requester also has self-service **My data** (account, notice acknowledgements, searches, report views, sign-ins, requests). Viewing it is audited.
- **Correction of account data:** "correct name" changes the display name and resolves the request.
- **Correction of registry data:** recorded with the registry and record reference, and referred to the department that can correct it (the Sub-Registrar, the Tehsildar, the lender on CERSAI, or the company with the Registrar of Companies). **The platform never changes official records.**
- **Erasure:** applies to the requester's own account only:
  - The account is deactivated and pseudonymised, and every session is ended.
  - The personal content of their searches, report views and sign-ins is redacted.
  - The audit trail and the request are kept.
  - Refused for administrator accounts and while a legal hold applies; a refusal is itself audited.
  - Registry records about property the person owns are not affected; that is an `not_applicable_official_record` outcome.

## 7. Incidents, access review, audit

**Incidents** (`PI-000123`):

- They record severity, affected data categories, an estimate of people affected and the detection time.
- Status moves forward only: open, investigating, contained, resolved, closed.
- They record when the Data Protection Board and the affected people were notified.
- The dashboard flags any incident whose Board report deadline (`incident_report_hours`, 72 shipped) has passed without notification.

**Access review** shows, per user, for a chosen period:

- searches, name searches, report views and distinct properties;
- refusals, by reason;
- purposes used.

It flags:

- repeated refusals;
- heavy name searching;
- unusually many report views;
- administrators searching personal data;
- inactive accounts.

An administrator signs off each review with a note (`access_reviews`, append-only).

**Audit:**

- Every privacy operation writes an audit entry: policy activation, notice acknowledgement, request create, status, note, reply, withdraw, view and documents, erasure (including blocked attempts), correction, holds, retention, incidents, access review, organisations and user-organisation changes.
- **Reading the audit log is itself audited** (`audit_viewed`, with the filters used), as is opening the access review, an administrator reading someone's request, and a user viewing their own data.
- The audit log can be filtered by action, user and purpose.

Append-only by trigger:

- `audit_log` (with the narrow redaction exception above)
- `notice_acknowledgements`, `privacy_request_events`, `privacy_incident_events`, `access_reviews`
- `governance_policies`: immutable except deactivation

Never deleted: `privacy_requests`, `privacy_incidents`, `retention_runs`, `legal_holds`.

## 8. Changing the policy

| Command | What it does |
|---|---|
| `property-check privacy show` | Show the policy in force |
| `property-check privacy diff` | Show what `config/privacy.toml` would change |
| `property-check privacy activate --note "why"` | Make the file the new version (audited) |
| `property-check privacy retention` | Preview |
| `property-check privacy retention --execute --note "monthly run"` | Apply |
| `property-check privacy archive-key` | Generate a key; store it in a secrets manager as `PC_ARCHIVE_KEY` |
| `property-check org create --name "…" --kind bank` | Add an organisation |
| `property-check org assign --email … --org "…"` | Link a user to an organisation |
| `property-check create-user … --role bank --org "…"` | Create a user; bank and official users need `--org` |

Administrators can make the same changes on **Privacy admin → Policy**: purposes, roles, name-search limits, retention, the notice and response times. Saving creates a new version with the reason and an itemised list of changes. Editing the file alone never changes the live system. Policy validation is strict: unknown keys, missing retention rules, disallowed actions, periods under 30 days and admin free-search are all rejected.

## DPDP Act reference map (for counsel; not a compliance claim)

| Act (as we read it) | What the platform provides | Open question |
|---|---|---|
| Notice (s.5) | Versioned notice; acknowledgement required before use | Content, the languages offered, and whether consent or another ground applies |
| Grounds for processing (s.4, s.6, s.7) | Purpose recorded for every search; role and organisation checks | The lawful ground for each user type and each processing activity (see the record of processing activities) |
| Purpose and storage limits, erasure when the purpose is served (s.8(7)) | Configurable retention, redaction, holds, review-due counts | Actual periods, and statutory retention duties that override them |
| Security safeguards (s.8(5)) | Argon2id, CSRF, append-only audit, encrypted archives, isolation | Database and backup encryption at rest; hosting |
| Breach intimation (s.8(6)) | Incident register, Board and people notification timestamps, overdue flag | The procedure, content and timelines the Rules require |
| Contact person, grievance redressal (s.8(9), s.8(10), s.13) | Grievance requests, response due dates, contact line in the notice | Who is appointed, and the response period |
| Access, correction, erasure (s.11, s.12) | Self-service "My data", request workflow, account correction and erasure | How identity is verified; requests from people who aren't users (owners) |
| Exemptions, government processing (s.17) | Officials limited to government organisations and a government purpose | Which exemptions, if any, apply to which flows |

## Unresolved legal prerequisites

These need a qualified lawyer before production. The software only makes each answer configurable.

1. **Lawful basis** for each processing activity and user type, especially citizens and banks seeing third-party owners' and borrowers' names, and whether the registries' own access rules carry over.
2. **Authority to use the source data**, meaning agreements or permissions for DORIS, DLRC, CERSAI and MCA21 data. This was already an open item from Milestones 1 and 2.
3. **The platform's role**: whether it is a data fiduciary or a processor (for example, for a government client), and whether it could be notified as a Significant Data Fiduciary.
4. **Retention periods** for every category, including statutory log-retention duties. For example, check the CERT-In directions on log retention against the 180-day sign-in default. Also decide which records must be kept regardless of erasure requests.
5. **Notice content and languages**, and whether acknowledgement is enough or explicit consent is needed for any user group.
6. **Appointment** of the grievance officer or contact person, and publication of their contact details. The notice says "to be appointed".
7. **Response timelines** for requests and grievances, and the **breach-reporting procedure and timelines** under the Rules. 30 days and 72 hours are placeholders.
8. **Identity verification** for requests. Today a request is tied to a signed-in account, and owners who aren't users have no channel yet.
9. **Children's data.** No age check exists; decide whether minors can be users.
10. **Not implemented:** the right to nominate (s.14), consent-manager integration, and any notice in languages other than English.
11. **Hosting and transfers.** No processing leaves the server today; the hosting location and any cross-border transfer need a decision.
12. **Infrastructure security:** database and backup encryption at rest, key management for `PC_ARCHIVE_KEY`, and restricting who can disable database triggers.
