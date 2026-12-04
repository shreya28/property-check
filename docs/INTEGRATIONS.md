# Integrations: cost, licences, privacy and limits

Every service and tool Property Check uses or could use, what it costs, its licence, what
data it would see, and how usage is controlled.

**The short version (4 December 2026):**
- **No paid service, cloud API or third-party processor is in use.** Everything runs on our own server with open-source software.
- **All four government registries are on CSV import** of synthetic data. No official API access or export agreement exists for any of them.
- **No external calls without the right setup.** No external API call is possible unless a source is put in authorised API mode with an authorisation reference, and, if it costs money, with recorded approval and a monthly budget.

Licences below are read from each installed package's own metadata, except where marked.
Prices and free-tier limits change, so anything marked **[confirm]** must be checked with the
provider before relying on it.

---

## 1. How usage and cost are controlled

All of this is configured centrally in `config/integrations.toml`, with environment variables
overriding the file.

| Control | Behaviour |
|---|---|
| **Modes** | Each source is `csv` (import files), `api` (authorised API) or `disabled`. Disabled or CSV sources make no API calls, and tests prove this. |
| **Authorisation** | API mode refuses to run without `authorization_ref`: the agreement or written permission that grants access. Writing an adapter does not mean an official API exists. |
| **Credentials** | Only in environment variables (named by `token_env`). The config file rejects anything that looks like a secret. Tokens are sent in headers only and redacted from errors and logs. |
| **Paid usage** | If `cost_per_call_inr` or `cost_per_record_inr` is above 0, no call is made until `paid_usage_approved = true`, `approved_by`, `approved_on` and `monthly_budget_inr` are all set. |
| **Monthly quotas** | `monthly_call_limit`, `monthly_record_limit` and `monthly_budget_inr` are checked before **every** request. A call that would pass a limit is refused before it's sent; the source shows "Monthly limit reached". Months follow IST. |
| **Rate limiting** | `requests_per_minute` per source. Calls are spaced out within each worker process. |
| **Retries** | Transient failures are retried with backoff (see `docs/CONNECTORS.md`). Every retry counts against quotas and budget. |
| **Usage tracking** | `api_usage` records calls, failed calls, refused calls, records and estimated cost (in paise) per source per month. This is shown on the admin **Sources** page and by `property-check usage`. |
| **Alerts** | The dashboard warns when calls, records or budget pass `alert_at_percent` (default 80%). |
| **Swapping providers** | Sources and processing providers are chosen in config. The matching engine never changes. |

**Known limits of these controls:**
- **Estimated cost only:** usage costs are estimates from the configured rates, not the provider's invoice. Reconcile them monthly.
- **Record limit can overshoot:** the record limit is checked before each call, so one page can take it over by up to one page of records.
- **Rate limit is per process:** it applies per worker process. Run one worker per deployment, or add a shared limiter before scaling out.

---

## 2. Government data sources

| Source | Data owner | Access today | Cost | Free tier | Privacy implications |
|---|---|---|---|---|---|
| **DORIS** (registered deeds) | Govt of NCT of Delhi, Revenue Department | None; synthetic CSV | Unknown until an agreement exists **[confirm]** | Unknown | Deeds name buyers and sellers, with addresses and prices: personal data under the DPDP Act. Purpose-limited, logged access only. |
| **DLRC** (Record of Rights) | Govt of NCT of Delhi, Revenue Department | None; synthetic CSV | Unknown **[confirm]** | Unknown | Owners' names, fathers' names, shares: personal data. |
| **CERSAI** (security interests) | CERSAI (Ministry of Finance) | None; synthetic CSV | **Searches are fee-based**; the per-search fee and terms for automated or bulk use must be confirmed **[confirm]** | None known | Borrower names and loan amounts: personal and financial data. |
| **MCA21** (company charges) | Ministry of Corporate Affairs | None; synthetic CSV | Unknown; some MCA document views are fee-based **[confirm]** | Unknown | Mostly company data, but charge documents can name individuals (directors, guarantors). |

**Rules:**
- Keep CSV mode until access is granted.
- Never scrape these portals.
- When a fee is agreed, set it in `cost_per_call_inr` or `cost_per_record_inr`, set a budget, and record the approval. Calls stay blocked until all of that is done.

---

## 3. Open-source software running on our server

None of these send data anywhere. "Cost" means licence cost; running them costs only our own server.

| Component | Used for | Licence | Cost | Privacy |
|---|---|---|---|---|
| PostgreSQL 16/17 + `pg_trgm` | Database, fuzzy name search | PostgreSQL Licence (permissive) **[from PostgreSQL project, not package metadata]** | Free | Data stays in our database |
| Tesseract OCR (`tesseract_local`) | Text from scanned deeds (Hindi + English) | Apache-2.0 **[from Tesseract project]** | Free | Runs locally; not installed on this Mac yet (see section 6) |
| indic_transliteration 2.3 (`indic_local`) | Devanagari to Latin, so Hindi names can be matched | MIT | Free | Runs locally |
| pypdf 7.2 (`pypdf_local`) | Text from PDF deeds | BSD-3-Clause | Free | Runs locally |
| FastAPI 0.165 | Web API | MIT | Free | n/a |
| Uvicorn 0.55 | Web server | BSD-3-Clause | Free | Access logs drop query strings, so search terms aren't logged |
| SQLAlchemy 2.1 | Database access | MIT | Free | n/a |
| Alembic 1.20 | Migrations | MIT | Free | n/a |
| psycopg 3.3 | PostgreSQL driver | LGPL-3.0-only | Free; LGPL obligations apply only if we modify and distribute psycopg itself | n/a |
| argon2-cffi 25.1 | Password hashing | MIT | Free | n/a |
| pydantic-settings 2.16 | Configuration | MIT | Free | n/a |
| httpx 0.29 | HTTP client for authorised APIs | BSD-3-Clause | Free | Only used in API mode |

The matching engine (normalisation, record linkage, warnings) is our own code and needs no
external service.

---

## 4. Third-party processing services: none in use

No cloud OCR, translation or transliteration API, AI service or analytics service is used.

**Before any external processing service could be added:**
- **It must declare that data leaves the server** (`data_leaves_server = True`).
- **The privacy guard then refuses personal data and property documents** unless `config/integrations.toml` records an approved privacy review for that provider: `privacy_review.approved`, `reference`, `approved_on` and `approved_data_classes`. Tests prove this.
- **Paid services follow the same cost rules as sources:** explicit approval and a monthly budget.
- **Data protection:** it needs a DPDP data-processing agreement, a check of where the data is stored, and a plan to delete it.

Cloud OCR and translation services from the large cloud providers were deliberately not used:
- **Privacy:** they would send deeds and names to a third party, outside the server we control.
- **Cost:** their free tiers and prices vary and change. If one is ever considered, document its current free-tier limits, price, data location and retention from the provider's own pages **[confirm at that time]**.

---

## 5. Development and hosting tools

| Tool | Used for | Licence / cost | Notes |
|---|---|---|---|
| Docker Desktop 4.x | Local containers | Free for personal use, education and small businesses; paid subscription required for larger organisations **[confirm current thresholds on docker.com]** | Docker Engine on Linux servers is open source (Apache-2.0) and is what production would use |
| Postgres.app | Local PostgreSQL on Mac | Free (PostgreSQL Licence) | Development only |
| GitHub (private repo) | Source code | Free plan includes private repositories **[confirm plan limits for CI minutes if Actions are added]** | Code only; no data. The demo data is synthetic. |

---

## 6. OCR status

**Docker image:**
- **Installed:** the image installs Tesseract 5.5 with Hindi and English data from Debian's packages.
- **Tested end to end (4 December 2026):** a scanned, image-only PDF of a synthetic deed went through `pypdf_local` and `tesseract_local` inside the container. Names and address came back correctly. **One character group in the registration number was misread** (`2024/SR-XI/1/001280` became `2024/SR-XI//00280`).
- **What that means:** OCR output must go to human review and must never create automatic links on its own.
- **Not yet tested:** Hindi text on real scans.

**Development Mac:** Tesseract isn't installed, because Homebrew's folders belong to another macOS
account. Until it's installed, the OCR provider reports "unavailable" there, and scanned PDF
pages are listed as unreadable rather than guessed. To install (needs your admin password):

```bash
sudo chown -R $(whoami) /usr/local/Cellar /usr/local/Homebrew /usr/local/var /usr/local/opt && brew install tesseract tesseract-lang
```

On a Linux server: `apt install tesseract-ocr tesseract-ocr-hin`.
