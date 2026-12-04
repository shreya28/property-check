# Deployment and operations

How Property Check is built, configured, deployed, monitored, backed up and rolled back. Everything here
runs on open-source software and needs no paid service. **Production deployment is disabled** until the
infrastructure, legal and data-access approvals listed at the end exist. Staging uses synthetic demo data
only. No real property data may be loaded anywhere until those approvals exist.

Contents: [Environments](#environments) · [Containers](#containers) · [Initial deployment](#initial-deployment)
· [Updates](#updates) · [Migrations](#migrations) · [Rollback](#rollback) · [Backups and restore](#backups-and-restore)
· [Health and monitoring](#health-and-monitoring) · [CI/CD](#cicd) · [Hosting options](#hosting-options)
· [Performance](#performance) · [Verification record](#verification-record) · [Production approval gate](#production-approval-gate)
· [Outstanding infrastructure](#outstanding-infrastructure)

---

## Environments

`PC_ENVIRONMENT` selects one of four profiles in `config/environments/`. The profiles are committed, and none of them holds a secret.

| | development | testing | staging | production |
|---|---|---|---|---|
| Purpose | your machine | test suite, CI | production-like rehearsal | live service (disabled) |
| Data | synthetic | synthetic (database name must contain `test`) | synthetic only | authorised data only, mounted at `/srv/authorised-data` |
| Unsafe settings | warn | warn | **refuse to start** | **refuse to start** |
| `.env` file read | yes | yes | **never** | **never** |
| HTTPS required, secure cookies | no | no | yes | yes |
| Logs | text | text | JSON | JSON |
| `/metrics` without a token | open | open | **404** | **404** |
| Extra start-up requirement | | | | `PC_PRODUCTION_APPROVAL_REF`, and the data directory must not be `data/demo` |

**Precedence (later wins):**
1. the profile;
2. `.env` (development and testing only);
3. secret files (`NAME_FILE`, `PC_SECRETS_DIR`);
4. real environment variables.

**Validation at start-up.** Settings are checked when they load. Bad URLs, unknown environments, negative pool sizes, an S3 store without a bucket, and a testing database without `test` in its name all fail at once with a clear message.

Then the security audit runs (`property-check check-config` runs the same check on its own). In staging and production, any HIGH finding stops the app. HIGH findings include:
- HTTPS or secure cookies off;
- missing MFA, backup or metrics keys;
- production without an approval reference, or pointed at demo data.

**Secrets.** Secrets are never in the image, the Compose files or the profiles. They come from:
- the environment;
- `*_FILE` paths (Docker or Kubernetes secrets);
- `PC_SECRETS_DIR` (a cloud secrets CSI driver, Vault agent).

The full list of keys and how to rotate each is in [SECURITY.md](SECURITY.md#secrets). Milestone 5 adds:
- `PC_BACKUP_KEY`
- `PC_MIGRATION_DATABASE_URL`
- `PC_METRICS_TOKEN`
- `PC_ALERT_WEBHOOK_URL`
- `PC_ERROR_TRACKING_DSN`
- `PC_S3_ACCESS_KEY_ID` and `PC_S3_SECRET_ACCESS_KEY`

## Containers

One image (`Dockerfile`) runs every role.

**Build**
- Multi-stage. Wheels are built in a throwaway stage, so the runtime has no compiler and no source checkout.
- Python 3.13 on Debian 13, with the PostgreSQL 17 client and Tesseract (Hindi and English).
- Runs as uid 10001.
- `HEALTHCHECK` on `/healthz`.
- The app never runs migrations when it starts.

**Services**

| Service | What it runs | Database role (staging/production) | Network |
|---|---|---|---|
| `db` | PostgreSQL 17: SCRAM authentication, data checksums, `pg_stat_statements` | superuser (administration only) | `backend` only, **no published port** |
| `migrate` | `property-check migrate`, once per deployment | `pc_owner` (owns the schema) | `backend` |
| `app` | web app (uvicorn), port 8000 | `pc_app` (rows only: no DDL, no TRUNCATE) | `backend`, `edge` |
| `worker` | source syncs, heartbeats, alert checks | `pc_app` | `backend`, `edge` |
| `backup` | daily encrypted backups with retention (opt-in in development) | `pc_backup` (read-only, plus CREATEDB for restore checks) | `backend` |
| `proxy` | Caddy: TLS, HTTP→HTTPS, security limits (staging/production only) | none | `edge`, fixed address 10.231.0.10 |

**Hardening on every app container**
- `read_only` root filesystem, with `/tmp` as tmpfs.
- `cap_drop: ALL` and `no-new-privileges`.
- `init`.
- Limits on CPU, memory and PIDs.
- Log rotation: json-file, 5 × 10 MB.

**Networking**
- `backend` is an internal Docker network with no route out.
- In development, the app is published on `127.0.0.1` only.
- In staging and production, only the proxy is published. Caddy returns 404 for `/metrics` and `/readyz` from outside.

**Database roles.** These are created by `deploy/postgres/initdb/10-roles.sh` when the data volume is first created. Their passwords come from the environment.

**Files**
- `docker-compose.yml`: development and the shared base.
- `deploy/compose.staging.yml`: the staging overlay.
- `deploy/compose.production.yml`: the production overlay; differs from staging only in its gates and ports.
- `deploy/proxy/Caddyfile`
- `deploy/staging.env.example`: the list of every value to provide.

## Initial deployment

On a Linux host with Docker Engine and Compose v2:

1. Clone the repository on the host, at a release commit.

2. Create the env file outside version control:

   ```bash
   cp deploy/staging.env.example deploy/staging.env
   chmod 600 deploy/staging.env
   ```

   Fill in every value:
   - passwords: `python3 -c "import secrets; print(secrets.token_hex(24))"`
   - keys: `property-check backup new-key`, `security new-mfa-key`, `privacy archive-key`

   On a real host, prefer injecting these from the secrets manager. Keep `PC_BACKUP_KEY` in at least two places: a backup is useless without it.

3. Set `PC_SITE_ADDRESS` to the staging domain, with DNS pointing at the host. Caddy then gets a Let's Encrypt certificate automatically. With `localhost`, it uses its own local CA, which is what the local tests below did.

4. Build or pull the image tag, then deploy:

   ```bash
   docker build --build-arg RELEASE=<tag> -t property-check:<tag> .    # or pull ghcr.io/…:<sha>
   deploy/deploy.sh staging <tag>
   ```

5. Load the synthetic data and create an administrator:

   ```bash
   docker compose -p property-check-staging -f docker-compose.yml -f deploy/compose.staging.yml \
     --env-file deploy/staging.env exec app property-check ingest
   ```

   Then run `… exec app property-check create-user --role admin …`. The administrator enrols two-factor at first sign-in.

6. Check `https://<site>/healthz`, and run `… exec app property-check status`.

### What `deploy/deploy.sh` does

Every step either completes or leaves the running release untouched or restored.

1. **Lock.** One deployment per environment at a time: `deploy/state/<env>/lock`.
2. **Preflight.** The image exists, and `check-config` passes inside it with this environment's settings. Unsafe settings stop here, before anything changes.
3. **Backup.** An encrypted pre-deploy backup taken with the current release. It is skipped only on the first deployment.
4. **Migrate.** The new image's migrations run as one transaction under an advisory lock. If they fail, nothing is applied and the old release keeps serving.
5. **Switch.** `app`, `worker` and `backup` start on the new image.
6. **Verify.** `/readyz` must pass inside the app (database, migrations, keys), and `/healthz` must pass through the TLS proxy, within `PC_VERIFY_SECONDS` (default 90).
7. **Roll back.** If verification fails, the previous image is started again, and the script exits with code 7.

Releases are recorded in `deploy/state/<env>/current`, `previous` and `history`.

Exit codes:

| Code | Meaning |
|---|---|
| 2 | usage or production gate |
| 3 | locked |
| 4 | preflight |
| 5 | backup |
| 6 | migration |
| 7 | verification failed (rolled back) |

## Updates

`deploy/deploy.sh staging <new-tag>` handles updates the same way. The database container stays up through every update. The app is briefly restarted: a single-host Compose deployment has a few seconds without service while the new app container starts. Zero-downtime updates need two app replicas behind the proxy, or a container platform with rolling updates (see [Hosting options](#hosting-options)).

## Migrations

**Policy: expand, then contract.** A migration may add tables, columns (nullable or with defaults), indexes and constraints that existing data satisfies. It never renames or drops something the previous release still uses.

A removal waits for a later release, once no running version needs it. That way the previous release always runs on the newer schema, so **an ordinary rollback needs no database change**.

0007 (this milestone) is expand-only:
- `uploaded_documents.content` becomes nullable;
- adds `storage_key`, `worker_heartbeats` and `ops_alerts`.

**Safety**
- Migrations run in their own container, as `pc_owner`, with `transaction_per_migration=False`: the whole upgrade is one transaction.
- `pg_advisory_lock(7302026)` serialises concurrent runs. A test holds the lock and checks that a second run waits.
- `lock_timeout` is 10 s: a migration that can't get a table lock fails cleanly instead of queueing behind traffic.

**Checks**
- `property-check migrate --check` exits 3 if migrations are pending.
- CI also checks:
  - `alembic check`: the models match the migrations;
  - every reversible downgrade (back to 0002), then upgrade again;
  - that the irreversible downgrade below 0002 is refused and changes nothing.

**On a large table**, use `CREATE INDEX CONCURRENTLY` in its own migration outside the transaction, and backfill in batches from a script rather than in the migration.

## Rollback

**Normal rollback (code only):**

```bash
deploy/rollback.sh staging          # the previous release
deploy/rollback.sh staging <tag>    # or a specific one
```

The previous image starts again and must pass readiness and the proxy check. The database is unchanged, because migrations are expand-only.

**Full rollback with data restore.** This is rare. It is for a release whose data change must itself be undone:

```bash
deploy/rollback.sh staging <tag> --restore-backup <backup-file>
```

The script:
1. verifies the backup by restoring it into a scratch database. If that fails, nothing changes (exit 4).
2. stops `app`, `worker` and `backup`;
3. **renames** the live database to `property_check_before_restore_<time>`. Nothing is deleted.
4. creates a fresh database with the same ownership and grants, and restores into it as `pc_owner`;
5. starts `<tag>` and checks readiness and the proxy.

If the restore fails, the original database is renamed back and the previous release is started again (exit 5).

**Writes made after the backup** are not in the restored database. They stay in the kept database, which an operator can inspect or copy from. Drop it once it's no longer needed. The script asks for confirmation unless `PC_CONFIRM=yes`.

## Backups and restore

**Format and encryption**
- `pg_dump` custom format, compressed, excluding UNLOGGED tables (rate counters) and `pg_stat_statements` (monitoring state; the restore re-creates it).
- The dump is encrypted as it streams with `PC_BACKUP_KEY`, in 1 MiB chunks. Each chunk is a Fernet token (AES-128-CBC + HMAC-SHA256) carrying its index and a final-chunk flag. Reordering, truncation and tampering are all detected.
- Unencrypted backups are refused, except in development with `--unencrypted`.

**Files and storage**
- Each backup has a JSON manifest with its SHA-256, migration revision, server version and size.
- Files are mode 600 in a mode 700 directory, in the `backups` volume. The app and worker mount that volume read-only, and only to report the newest backup's age.
- Copy the volume off the host: object storage with versioning, or another region.
- The key must be stored separately from the backups.

**Schedule.** The `backup` service takes one backup a day after `PC_BACKUP_HOUR_UTC` (20:00 UTC = 01:30 IST). It then prunes backups older than `PC_BACKUP_RETENTION_DAYS`, always keeping the newest `PC_BACKUP_MIN_KEEP`:

| | Retention | Always keep |
|---|---|---|
| staging | 7 days | 3 |
| production | 30 days | 7 |

An alert fires if the newest backup is older than `PC_ALERT_BACKUP_MAX_AGE_HOURS` (26).

**Commands**

```bash
property-check backup new-key                     # print a new PC_BACKUP_KEY
property-check backup create [--label L]
property-check backup list | prune [--dry-run]
property-check backup verify [FILE]               # restore into pc_restore_check_*, check, drop
property-check backup restore FILE --target-env VAR   # into an EMPTY database whose URL is in $VAR
```

`verify` and `restore` check the restored database before they report success:
- the migration revision matches the manifest;
- the protective triggers are present (append-only audit log, no-delete evidence);
- row counts are reported.

Run `backup verify` after every key rotation, and at least monthly. Record each run in the operations log.

**Point-in-time recovery (PITR).** Logical dumps restore to the moment of the dump, not to any second. PITR needs WAL archiving. The base Compose file sets `wal_level=replica` so either option works:
- **Managed PostgreSQL** (AWS RDS/Aurora, Azure Flexible Server, Google Cloud SQL, DigitalOcean): turn on automated backups with PITR (7–35 days) in the provider. Keep the nightly encrypted logical dumps as a second, provider-independent copy.
- **Self-hosted:** add pgBackRest or WAL-G (both open source) with an object-storage repository: `archive_mode=on`, `archive_command`, a weekly full backup and continuous WAL. Practise a timed recovery to a timestamp in staging before relying on it.

**Restore procedure (manual, any environment)**
1. Create an empty database owned by the schema owner.
2. Run `property-check backup restore FILE --target-env PC_RESTORE_TARGET`, with the target URL in that variable, never on the command line.
3. Re-apply the grants, as in `deploy/rollback.sh`.
4. Check the output, then point `PC_DATABASE_URL` at it, or rename the databases.

`deploy/rollback.sh --restore-backup` automates exactly this for Compose.

## Health and monitoring

**Probes**

| Endpoint | Meaning | Database call | Exposed publicly |
|---|---|---|---|
| `GET/HEAD /healthz` | liveness: the process serves requests | no | yes (load balancers) |
| `GET/HEAD /readyz` | readiness: database, migrations at head, MFA keys present, object store (if used). 503 with check names only, no error text | yes (2 s timeout) | no (404 at the proxy) |
| `GET /metrics` | Prometheus metrics, bearer `PC_METRICS_TOKEN` | yes | no (404 at the proxy) |

**Metrics** (`pc_*`):

| Area | Metrics |
|---|---|
| Requests | per route template and status, latency histograms, requests in flight |
| Database statements | latency by operation, slow statements (over `PC_DB_SLOW_QUERY_MS`, default 500 ms; the log line shows the statement shape only) |
| Connection pool | size, in use, overflow |
| Database | up, size, connections, cache hit ratio, deadlocks, longest open transaction |
| Worker | heartbeat age, sync jobs by source and outcome |
| Sources | consecutive failures, time since last success, queued jobs |
| Backups and alerts | newest backup age, alerts raised |
| Errors and build | unhandled errors, release and environment |

**Status from the shell**
- `property-check status [--json]`: the same picture, plus the slowest statements from `pg_stat_statements` (normalised SQL, no values).

**Logs**
- One JSON object per line on stdout, with `ts`, `level`, `logger`, `msg`, `env`, `release`, `request_id`, plus event fields.
- Request lines carry the method, **route template** (`/api/property/{public_id}`), status and duration. They never carry the path, query string, IP address, user, email or search text.
- Secrets and connection strings are redacted from every message and traceback. uvicorn's own access log is off.
- The proxy keeps no access log, and its request id is passed through as `X-Request-ID`.
- **Verified in staging:** requests that carried an address, a property id, an email and a password produced log lines containing none of them.

**Alerts**
- The worker evaluates alert conditions every `PC_ALERT_CHECK_MINUTES`; `property-check alerts check` does the same by hand. Conditions:
  - no sync worker checked in for 10 minutes;
  - a source failing 3 times in a row;
  - 20 or more queued syncs;
  - no backup in 26 hours (staging and production only);
  - a burst of 20 server errors in 5 minutes, across all app containers;
  - high-severity security events in the last 15 minutes.
- Alerts are de-duplicated in `ops_alerts`, re-sent hourly while they last, and followed by a "RESOLVED" message.
- Delivery is to `PC_ALERT_WEBHOOK_URL`, as JSON `{"text": …}`, https only in staging and production. Slack, Mattermost, Google Chat and ntfy accept this format directly. Without a webhook, alerts are only logged at error/critical level.
- Messages contain counts, source names and times only.

**Error tracking (optional)**
- Install the `observability` extra and set `PC_ERROR_TRACKING_DSN`.
- It works with self-hosted GlitchTip or Sentry (both open source) or a hosted plan.
- Events are scrubbed before sending: no request bodies, cookies, query strings, user details or local variables.

**Suggested open-source stack**
- Prometheus scraping `/metrics` over the private network, with the token.
- Grafana dashboards.
- Loki or any log store reading container stdout.
- Uptime Kuma for `/healthz` from outside.

None of this is set up yet. See [Outstanding infrastructure](#outstanding-infrastructure).

## CI/CD

`.github/workflows/ci.yml` runs on every pull request and on every push to `main`.

| Job | What it checks |
|---|---|
| Lint and static checks | `ruff` (pyflakes and syntax errors); byte-compiling; `node --check` on the front-end JavaScript; `bash -n` on the deploy scripts; no secret-looking values in the profiles; settings load in all four profiles |
| Tests | full pytest suite against a PostgreSQL 17 service, with the PostgreSQL 17 client (backup tests) and Tesseract installed |
| Migration validation | pending → upgrade → nothing pending → `alembic check` → downgrade to 0002 and back → the irreversible downgrade is refused atomically → synthetic data loads |
| Dependency audit and secret scan | `pip-audit`; `gitleaks` over the whole git history |
| Image | build; non-root and no `.env`, tests or git in the image; the image applies the staging profile; Trivy (HIGH/CRITICAL with a fix available); Compose smoke test (db, migrate, app, worker, health, readiness, ingest, status, encrypted backup and verify, database port not published) |
| Publish (main only) | pushes `ghcr.io/<owner>/property-check:<commit-sha>`, **only if** the repository variable `PUBLISH_IMAGES` is `true` |
| Staging (main only) | runs `deploy/deploy.sh staging <sha>` on the staging host over SSH, **only if** `STAGING_DEPLOY_ENABLED` is `true` and the `staging` GitHub environment's secrets exist |

`.github/workflows/deploy-production.yml` is **manual and disabled**:
- it needs `PRODUCTION_DEPLOY_ENABLED=true`;
- a `production` GitHub environment with required reviewers (every run waits for a person to approve);
- a full commit SHA that CI has already published;
- an approval reference that matches `PC_PRODUCTION_APPROVAL_REF` on the host. The app itself also refuses to start in production without one.

On the host, `deploy.sh` additionally needs `PC_ALLOW_PRODUCTION=yes`.

There is no `latest` tag: every deployment names an exact release, so a rollback is unambiguous.

## Hosting options

Nothing here assumes an account exists. The app needs these pieces, each with a free or open-source option:

| Need | Self-hosted / open source | Managed equivalents |
|---|---|---|
| Container hosting | one VM with Docker Compose (this repository), or k3s | AWS ECS/Fargate, Azure Container Apps, Google Cloud Run, Fly.io |
| PostgreSQL 15+ | the `db` service, plus pgBackRest/WAL-G for PITR | RDS/Aurora, Azure Flexible Server, Cloud SQL |
| Connection pooling | PgBouncer in transaction mode (`PC_DB_EXTERNAL_POOLER=true`: the app then uses no pool of its own and no server-side prepared statements) | RDS Proxy, Azure built-in PgBouncer |
| Documents (privacy requests) | in PostgreSQL (default), or MinIO/Ceph | S3, R2, Azure Blob via S3 API, GCS interoperability |
| Secrets | Docker/Kubernetes secrets, Vault, SOPS | AWS Secrets Manager / Azure Key Vault / GCP Secret Manager, through `*_FILE` or `PC_SECRETS_DIR` |
| TLS | Caddy (included) with Let's Encrypt | the platform's load balancer |
| Monitoring | Prometheus, Grafana, Loki, Uptime Kuma, GlitchTip | CloudWatch, Azure Monitor, Grafana Cloud free tier |

**Object storage for documents** (`PC_DOCUMENT_STORAGE=s3`, with the `objectstorage` extra):
- The bucket must be private, with versioning and default encryption.
- The app writes each object with server-side encryption (`PC_S3_SSE`) under a random key that contains no names.
- Downloads always go through the app, which keeps every access check and audit entry. No public or pre-signed links are issued.
- When retention or erasure deletes a document row, the object is deleted after the transaction commits.
- Readiness checks the bucket.

**Database connections**
- Per process: pool 5 + overflow 5 (production 10 + 10), with pre-ping, LIFO reuse and recycling after 30 minutes.
- Every connection sets `statement_timeout` (15 s), `lock_timeout` (5 s) and `idle_in_transaction_session_timeout` (60 s). Behind PgBouncer, the same limits are set on the role (`ALTER ROLE … SET`) instead.
- `pc_app` has a connection limit of 60. Size `max_connections` for app instances × (pool + overflow) + worker + backup + administration.
- Use PgBouncer once you run more than a few app instances.

## Performance

`tools/benchmark.py` is reproducible: the same command gives the same synthetic input every time. It:
1. creates a dedicated benchmark database;
2. generates synthetic data with a fixed seed;
3. times migration, ingest and full recompute;
4. counts SQL statements per request;
5. starts the real server and measures latency, sequentially and with concurrent clients (one synthetic user each).

Results are written to `reports/benchmark-<time>.json`. The tool refuses to report a run with any failed request.

```bash
.venv/bin/python tools/benchmark.py --properties 2000 --requests 300 --concurrency 1 8
```

**Result of that command, 4 December 2026**

Setup: MacBook (Apple silicon, arm64, 8 cores), macOS; Python 3.13.7; PostgreSQL 17.12 (Postgres.app). One uvicorn process, with client, server and database on the same machine. Code at `a87efc7` plus the Milestone 5 changes (not yet committed). Every request returned 200.

Dataset: 3,902 source records and 2,025 properties; database 39.6 MB.

Batch steps:

| Step | Time |
|---|---|
| Migrations on an empty database | 0.19 s |
| Ingest, including matching | 4.23 s |
| Full recompute of all matches | 2.47 s |

SQL statements per request: search 7, property page 11, `/readyz` 3. These are fixed, whatever the number of results, so there are no per-row queries.

| Scenario (300 requests) | p50 ms | p95 ms | p99 ms | Requests/s |
|---|---|---|---|---|
| search, 1 client | 5.8 | 7.5 | 9.2 | 170 |
| search, 8 clients | 14.8 | 32.4 | 57.0 | 468 |
| property page, 1 client | 4.1 | 6.3 | 8.2 | 219 |
| property page, 8 clients | 19.9 | 34.8 | 47.0 | 374 |
| `/healthz`, 1 client | 0.55 | 0.59 | 0.68 | 1,758 |
| `/readyz`, 1 client | 2.2 | 2.6 | 3.3 | 412 |

**What these numbers do and don't say.** They describe this laptop, this synthetic dataset and this commit only. They are not production capacity: there is no network hop, no TLS, one process and a small dataset.

The measurements showed no hotspot, so no optimisation was made beyond the connection-handling changes above:
- statement counts are constant per request;
- sequential p95 is under 8 ms;
- under 8 concurrent clients, latency rises because one process serves every request.

The known scaling limit is unchanged: the **full recompute** grows with the whole dataset (2.5 s at 2,025 properties). City-scale data needs incremental, per-property recompute (README, "What's not done").

Before production, run the benchmark on the target hardware with a realistic synthetic volume, and add more app instances or uvicorn workers as the measurements require.

**Container start-up.** The image byte-compiles everything at build time. In the local staging test, a release switch, from starting the new containers to passing readiness through the proxy, took about 8 seconds.

## Verification record

Run on 4 December 2026 on the development Mac (Docker Desktop, Compose v5), with synthetic data only. All test stacks were removed afterwards.

**Automated checks**
- **Tests:** 358 passed (327 existing + 31 new in `tests/test_operations.py`). The backup tests ran against real `pg_dump`/`pg_restore` 17.
- **Lint and static checks:** ruff clean (four unused-import findings fixed), JavaScript and shell scripts parse, profiles are clean, all four profiles load. `pip-audit`: no known vulnerabilities.
- **Migrations:** on a fresh database:
  - `--check` exits 3, then migrate, then `--check` passes;
  - `alembic check` is clean;
  - downgrade to 0002 and upgrade again;
  - downgrade below 0002 is refused, and the database stays at 0007;
  - ingest works.

**Image and development stack**
- **Image:** builds. Runs as uid 10001. No `.env`, tests, git, reports or backups inside. `pg_dump` 17.12 and Tesseract 5.5 present. The staging profile applies inside the image.
- **Development stack:**
  - db, migrate, app and worker become healthy, and the database port is not published;
  - `/healthz` and `/readyz` return 200;
  - `/metrics` returns 401 without the token and 48 metric lines with it;
  - ingest works;
  - an encrypted backup is created and its verify-restore succeeds;
  - `status` reports correctly.

**Staging stack** (TLS proxy on `localhost:8443`, least-privilege roles)
- **First deployment:** the first attempt was **stopped by the preflight**: the image wasn't applying the staging profile, so HTTPS enforcement was off. After the fix, the deployment passed.
- **Proxy:**
  - HTTPS `/healthz` returns 200, and HTTP redirects to HTTPS (308);
  - `/metrics` and `/readyz` return 404 publicly;
  - HSTS, CSP and the other security headers are present, and there is no Server header;
  - only the proxy is published, on 127.0.0.1.
- **Database roles:**
  - `pc_app` can read and write rows but cannot CREATE, TRUNCATE or DROP;
  - the audit log refuses UPDATE and DELETE, even from `pc_owner`;
  - `pc_backup` cannot write.
- **Logs:** JSON only, with none of the canary values in them.
- **Backups:** encrypted backup files are mode 600 in a mode 700 directory. Verify-restore ran as `pc_backup`.

**Deployments and rollbacks**
- Updated m5a → m5b, with a pre-deploy backup taken.
- **Deliberately broken release:**
  - The first attempt exposed a script bug: the deployment stopped without rolling back, and the site returned 503. Fixed.
  - `rollback.sh` recovered the site.
  - On a second attempt with the fixed script, the broken release failed verification and was rolled back automatically to m5b (exit 7, public health 200).
- `rollback.sh` to the previous release worked.
- **Restore rollbacks:** `rollback.sh --restore-backup` ran twice.
  - The restored database matched the backup.
  - A write made after the backup was kept in the renamed database.
  - Tables are owned by `pc_owner`, all 29 triggers are present, the app is ready and can write.
- A missing backup was refused before anything changed (exit 4).
- **Not exercised:** the branch that puts the original database back after a *failed* restore. The verify-first step makes reaching it unlikely.

**Not run locally**
- **GitHub Actions itself:** it runs only on GitHub, after a push. The workflow files were parsed and structurally checked, and each job's commands were run locally as listed above.
- **actionlint, gitleaks and Trivy:** their container images weren't pulled on this machine. They run in CI.

## Production approval gate

Production stays off until all of the following are recorded. Recording them is a decision for the project owners, not something the code can do:

1. **Legal and data access**
   - written permission from each data owner (DORIS, DLRC, CERSAI, MCA21) for the intended use ([CONNECTORS.md](CONNECTORS.md#7-external-permissions-still-required));
   - the DPDP Act review: legal basis, notice text, retention periods, grievance officer ([PRIVACY.md](PRIVACY.md#unresolved-legal-prerequisites)).
2. **Security**
   - an external penetration test of the staging deployment;
   - closure of the HIGH items in [SECURITY.md](SECURITY.md#known-limitations).
3. **Infrastructure**
   - a hosting account, data location in India (if required by the data owners), a domain and DNS;
   - managed or self-hosted PostgreSQL with PITR;
   - off-host backup storage;
   - a secrets manager;
   - monitoring with an on-call alert destination.
4. **Operations**
   - a named owner for deployments, a timed restore drill on staging, and an incident-response contact.

Then:
- set `PC_PRODUCTION_APPROVAL_REF` to the approval record's reference;
- create the `production` GitHub environment with reviewers;
- set `PRODUCTION_DEPLOY_ENABLED=true`.

## Outstanding infrastructure

None of these exist yet, and none were assumed:

**Hosting and network**
- A staging host or container platform, and a production one.
- A domain and DNS, so real TLS certificates can be issued (TLS has only been tested with Caddy's local CA).

**Database and storage**
- Managed PostgreSQL, or PITR tooling (pgBackRest/WAL-G) for the self-hosted database.
- Off-host, versioned storage for backups.
- An S3-compatible bucket, if documents should live outside the database.

**Secrets**
- A secrets manager.
- Two separate places to keep `PC_BACKUP_KEY`.

**Monitoring**
- Prometheus, Grafana and a log store.
- An alert webhook destination, and an uptime check.
- Optionally, GlitchTip.

**GitHub configuration**
- The `staging` and `production` environments, with reviewers.
- Repository variables: `PUBLISH_IMAGES`, `STAGING_DEPLOY_ENABLED`, `PRODUCTION_DEPLOY_ENABLED`.
- SSH deploy keys stored as environment secrets.
- Note: this is a private repository, so Actions minutes count against the account's free allowance.
