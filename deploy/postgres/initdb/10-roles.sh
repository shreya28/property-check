#!/bin/bash
# Least-privilege database roles (runs once, when the data volume is first created):
#   pc_owner   owns the schema; used only by migrations (PC_MIGRATION_DATABASE_URL)
#   pc_app     the app and worker: read/write rows, no DDL, no TRUNCATE (PC_DATABASE_URL)
#   pc_backup  pg_dump: read everything, write nothing in this database (CREATEDB for restore checks)
# The superuser from POSTGRES_USER is for administration only and is used by no service.
# Passwords come from the container environment (deploy/staging.env, a secrets manager in real use).
set -euo pipefail
: "${PC_DB_OWNER_PASSWORD:?}" "${PC_DB_APP_PASSWORD:?}" "${PC_DB_BACKUP_PASSWORD:?}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v owner_pw="$PC_DB_OWNER_PASSWORD" -v app_pw="$PC_DB_APP_PASSWORD" -v backup_pw="$PC_DB_BACKUP_PASSWORD" \
  -v db="$POSTGRES_DB" <<'SQL'
CREATE ROLE pc_owner LOGIN PASSWORD :'owner_pw';
CREATE ROLE pc_app LOGIN PASSWORD :'app_pw' CONNECTION LIMIT 60;
CREATE ROLE pc_backup LOGIN PASSWORD :'backup_pw' CONNECTION LIMIT 3;
GRANT pg_read_all_data TO pc_backup;
-- CREATEDB only so `backup verify` can restore into a throwaway pc_restore_check_* database and drop it.
ALTER ROLE pc_backup CREATEDB;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO pc_owner, pc_app, pc_backup;
ALTER DATABASE :"db" OWNER TO pc_owner;
ALTER SCHEMA public OWNER TO pc_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO pc_app, pc_backup;
-- Everything pc_owner creates later (every migration) is usable, row by row, by the app.
ALTER DEFAULT PRIVILEGES FOR ROLE pc_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO pc_app;
ALTER DEFAULT PRIVILEGES FOR ROLE pc_owner IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO pc_app;
ALTER ROLE pc_app SET statement_timeout = '15s';
ALTER ROLE pc_app SET idle_in_transaction_session_timeout = '60s';
-- Per-statement timings for `property-check status` (normalised SQL, no values).
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
GRANT pg_read_all_stats TO pc_app;
SQL
