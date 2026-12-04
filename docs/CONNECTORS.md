# Source connectors

How Property Check gets data from DORIS, DLRC, CERSAI and MCA21, how syncs are tracked, and how
to add a new source.

**Status, 4 December 2026:** every source runs on **CSV imports of synthetic data**. No official
API or data-sharing agreement exists for any of the four. The API adapter is built and tested
against a mock server, and it stays **disabled** until real access is granted and configured.
Nothing here scrapes a government website, and nothing should.

---

## 1. Architecture

```
                 ┌──────────────── connectors (property_check/connectors/) ────────────────┐
 CSV export  ──► │ CsvConnector       ┐                                                    │
 granted API ──► │ HttpJsonConnector  ├─ common interface: check · pages(cursor) ·         │
 custom      ──► │ (spec.factory)     ┘  normalize · watermark · data_as_of                │
                 │ registry: SourceSpec per source (schema, feeds, permissions)             │
                 └──────────────────────────────────┬───────────────────────────────────────┘
                                                    ▼
 sync engine (property_check/sync.py): one transaction per source sync
   lock source ─► pull pages from cursor ─► schema check ─► validate each record
   ─► store new versions as evidence ─► recompute derived tables ─► commit
   ─► record SyncRun, rejections, SourceStatus (freshness, cursor, errors)
                                                    ▼
 background worker (`property-check worker`): runs queued, retried and scheduled syncs
```

### The connector interface (`connectors/base.py`)
| Member | Purpose |
|---|---|
| `check()` | Raise `ConfigError` if the configuration can't work (missing URL, credential, file). |
| `pages(cursor)` | Yield `Page`s of `RawRecord`s changed since `cursor` (None = everything). Handles retrieval and pagination. |
| `normalize(raw)` | Map a raw record to the source's canonical fields (the names the matching engine reads), applying any field map. |
| `watermark` | The cursor to store after a successful sync (incremental sync). |
| `data_as_of` | How fresh the source data is, if the source says. |
| errors | `TransientError` (retried), `AuthError`, `ConfigError`, `SchemaChangeError`, `CorruptImportError`, `ConnectorError`. |

### Authentication
Configured per source; secrets are read from environment variables at call time, never stored
in the database, never logged, and redacted from every error message. Supported: `none`,
`bearer` (Authorization header) and `header` (a named header such as `X-Api-Key`). For
production, inject these variables from a secrets manager rather than a `.env` file.

### Retries
- **Inside a sync:** network errors, HTTP 429 and HTTP 5xx are retried with exponential backoff and jitter, and `Retry-After` is honoured. HTTP 401/403 and other 4xx errors are not retried.
- **Across syncs:** a sync that fails with a retryable error queues a new run with growing delays (2, 4, then 8 minutes; 3 automatic retries). The background worker runs it. An administrator can also retry at any time from the dashboard.

---

## 2. What each sync guarantees

| Guarantee | How |
|---|---|
| **Original evidence is never overwritten** | `source_records` keeps every distinct version of every record (`version`, `is_latest`, `content_hash`). A database trigger rejects any change to a stored payload and any DELETE or TRUNCATE. |
| **Duplicate ingestion is harmless** | A record whose content hash matches its latest version is counted `unchanged` and not stored again. An unchanged CSV file is skipped entirely. |
| **Invalid records are rejected safely** | Each record is validated against the source schema: required values, dates, amounts, enumerations and ID formats. Rejections are stored with field-level reasons that never include the values. If more than 20% of a batch (of 10 or more records) is invalid, nothing is imported. |
| **Schema changes can't corrupt data** | A missing required field, or a field the schema doesn't know, blocks the whole sync before anything is written. An administrator reviews it and can accept new fields (they're kept in the raw payload, not passed to matching). A missing *required* field can't be accepted; the source or field mapping must be fixed. |
| **Atomic** | Storing records and recomputing derived data happen in one transaction. A failure leaves no partial import. |
| **One at a time** | A per-source PostgreSQL advisory lock; a second concurrent sync of the same source is skipped. |
| **Read-only** | Connectors only read from sources; nothing is ever written back. |
| **No sensitive logging** | Logs carry source names and counts only. Web access logs drop query strings, which can contain names. |

### Tracking tables
- `sync_runs`: one row per attempt, with trigger, status, attempt number, cursor before and after, counts (processed, inserted, updated, unchanged, rejected), and a redacted error.
- `sync_rejections`: the rejected records of a run, with row number, record ID and reasons.
- `source_status`: one row per source, with status, last attempt, last success, data as of, cursors per connector kind, consecutive failures, last error, any pending schema change, and accepted extra fields.

The admin dashboard's **Sources** tab and `property-check sources` show all of this.

---

## 3. The four connectors

Each source is a small module in `connectors/`, with its schema, the engine record type it
feeds, its default CSV file, and the access it still needs. All four run on CSV today.

| Source | Module | Record ID | Feeds | Today | Access still needed (see section 6) |
|---|---|---|---|---|---|
| DORIS (registered deeds) | `doris.py` | `registration_no` | DORIS | CSV | Delhi Revenue Department agreement |
| DLRC (rural Record of Rights) | `dlrc.py` | `record_id` | DLRC | CSV | Delhi Revenue Department agreement |
| CERSAI (bank and FI security interests) | `cersai.py` | `security_interest_id` | CERSAI | CSV | CERSAI access terms for programmatic use |
| MCA21 (company charges) | `mca21.py` | `charge_id` | MCA21 | CSV | MCA confirmation of an API or bulk-data service |

---

## 4. Configuration

Sources are configured centrally in `config/integrations.toml`: mode, authorisation reference, limits, costs and approvals. Environment variables override the file. Quotas, cost controls and processing providers are described in [INTEGRATIONS.md](INTEGRATIONS.md). Environment overrides, per source (`SRC` = `DORIS`, `DLRC`, `CERSAI`, `MCA21` or any registered source); each also has a lower-case key in the TOML file:

| Variable | Meaning | Default |
|---|---|---|
| `PC_SRC_CONNECTOR` | `csv`, `api` or `disabled` | `csv` |
| `PC_SRC_CSV_PATH` | CSV file to import | `PC_DATA_DIR/sources/<file>` |
| `PC_SRC_API_BASE_URL` | HTTPS base URL of a granted API; empty keeps the source disabled | empty |
| `PC_SRC_API_RECORDS_PATH` | Path of the records endpoint | `/records` |
| `PC_SRC_API_AUTH` | `none`, `bearer` or `header` | `bearer` |
| `PC_SRC_API_TOKEN_ENV` | Name of the variable holding the secret | `PC_SRC_API_TOKEN` |
| `PC_SRC_API_KEY_HEADER` | Header name when auth is `header` | `X-Api-Key` |
| `PC_SRC_API_FIELD_MAP` | JSON mapping source field names to canonical names | none |
| `PC_SRC_API_PAGE_SIZE` | Records per page | 200 |
| `PC_SRC_SYNC_INTERVAL_MINUTES` | Background sync interval; 0 means manual only | 0 |
| `PC_SRC_API_AUTHORIZATION_REF` | The agreement or permission granting API access; **required** for API mode | empty |
| `PC_SRC_API_REQUESTS_PER_MINUTE` | Rate limit | 30 (CERSAI 10) |
| `PC_SRC_API_MONTHLY_CALL_LIMIT` / `_RECORD_LIMIT` | Monthly quotas (0 records = no cap; 0 calls = none allowed) | 10000 / 0 |
| `PC_SRC_API_COST_PER_CALL_INR` / `_COST_PER_RECORD_INR` | Agreed charges; above 0 makes the source paid | 0 |
| `PC_SRC_API_MONTHLY_BUDGET_INR` | Required for a paid source | 0 |
| `PC_SRC_API_PAID_USAGE_APPROVED` / `_APPROVED_BY` / `_APPROVED_ON` | Required before any paid call | false / empty |

### The feed contract the HTTP adapter speaks (v1)
This is **Property Check's own documented interface**, not any government API:

```
GET {base_url}{records_path}?limit=N[&updated_since=<watermark>][&page_token=<token>]
Authorization: Bearer <token>            (or the configured header)

200 OK
{
  "records": [
    {"id": "<source record ID>", "updated_at": "2026-12-01T10:00:00Z",
     "fields": { "<field>": "<value>", ... }}
  ],
  "next_page_token": "<opaque>" | null
}
```

- `updated_since` is the highest `updated_at` from the previous successful sync.
- `fields` may use the source's own names; `PC_SRC_API_FIELD_MAP` maps them to canonical ones.

When a real source API is granted and differs from this contract, there are two ways in:
- **Gateway:** run a thin gateway that translates the real API into this contract.
- **Subclass:** write a subclass of `HttpJsonConnector` that overrides `fetch_page()` and `parse()`, and register it with `SourceSpec(factory=...)`.

---

## 5. Commands

```bash
property-check ingest [--dir DIR] [--force]   # manual CSV import for every source, then one rebuild
property-check sync [SOURCE ...] [--force]    # sync now through each source's configured connector
property-check worker [--once] [--poll 5]     # run queued, retried and scheduled syncs
property-check serve --with-worker            # single machine: web app plus worker thread
property-check sources                        # status, freshness and last error per source
property-check accept-schema SOURCE           # accept new fields after a blocked schema change
```

Admin API (all audited; POSTs need the CSRF token):

| Endpoint | What it does |
|---|---|
| `GET /api/admin/sources` | The dashboard data |
| `POST /api/admin/sources/{SOURCE}/sync` | Body `{"force": false}`. Returns 202 with the queued run; 409 if one is already queued or running |
| `POST /api/admin/sources/{SOURCE}/accept-schema` | Accepts the new fields after a blocked schema change |
| `GET /api/admin/sources/{SOURCE}/runs/{id}/rejections` | Lists a run's rejected records |

Every property report includes `freshness`: last successful sync and data-as-of per source.

---

## 6. Adding a new source

The matching engine does not change. Here is an example for MCD property-tax dues:

1. **Schema.** Create `connectors/mcd_tax.py` with a `SourceSchema` listing its fields, which are required, and their formats.
2. **Register it.** Call `register(SourceSpec(source="MCDTAX", title=..., schema=..., feeds=None, csv_file="mcd_tax.csv", permissions="..."))`.
   - `feeds=None`: records are stored, versioned, validated and tracked, with freshness on the dashboard, but not used for matching yet. Using them in reports later is a separate engine feature (for example, a new warning type).
   - `feeds="DORIS"`, or another existing type: the source supplies more records of that type, normalised to that type's canonical fields, and they flow straight into matching. A test proves this.
3. **Load it.** Import the module in `registry._load_builtins()`.
4. **Configure it.** Use `PC_MCDTAX_CONNECTOR`, plus `PC_MCDTAX_API_*` once access exists.
5. **Test it.** Add tests for the schema with real-shaped sample data. Use anonymised or synthetic records only.

---

## 7. External permissions still required

Nothing below is in place. Each needs an agreement, or at least written confirmation from the
data owner, before its connector is switched from CSV to API.

| Source | Data owner | What we need | Open questions |
|---|---|---|---|
| DORIS | Govt of NCT of Delhi, Revenue Department (Registration) | Read-only access to registered-deed data by API or scheduled export; permission for the stated purposes | Whether an API exists; update frequency; coverage of older (scanned) deeds |
| DLRC | Govt of NCT of Delhi, Revenue Department (Land Records) | Read-only access to Record of Rights data by API or export | Same as DORIS; mutation-update frequency |
| CERSAI | CERSAI (under the Ministry of Finance) | Registered access, plus agreed terms for automated or bulk searches | Per-search fees at volume; whether bulk or API access is offered |
| MCA21 | Ministry of Corporate Affairs | Confirmation of an API or bulk-data product covering the index of charges, and its licence | Whether property details are included |

Also required before using real data:
- **DPDP Act, 2023:** a data-protection assessment, purpose limitation, retention and deletion rules, a grievance officer, and data-processing agreements.
- **Security:** a review of where the secrets are stored.
