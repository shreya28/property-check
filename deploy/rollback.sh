#!/usr/bin/env bash
# Roll back a Compose deployment.
#
#   deploy/rollback.sh staging|production [IMAGE_TAG]
#       Run the previous release again (or IMAGE_TAG). No database change: migrations are expand-only,
#       so an older release runs on the newer schema. This is the normal rollback.
#
#   deploy/rollback.sh staging|production IMAGE_TAG --restore-backup BACKUP_FILE
#       Full rollback, for the rare release whose data or schema change must be undone: stops the app,
#       keeps the current database under a new name (nothing is deleted), restores the backup into a fresh
#       database, then runs IMAGE_TAG on it. Writes made after the backup are NOT in the restored database
#       (they stay in the kept one). Asks for confirmation unless PC_CONFIRM=yes.
set -euo pipefail
cd "$(dirname "$0")/.."

ENVIRONMENT=${1:?usage: deploy/rollback.sh staging|production [IMAGE_TAG] [--restore-backup FILE]}
case "$ENVIRONMENT" in staging|production) ;; *) echo "environment must be staging or production" >&2; exit 2;; esac
STATE=deploy/state/$ENVIRONMENT
TAG=${2:-$(cat "$STATE/previous" 2>/dev/null || true)}
[ -n "$TAG" ] || { echo "no previous release recorded; pass IMAGE_TAG" >&2; exit 2; }
RESTORE=""
if [ "${3:-}" = "--restore-backup" ]; then RESTORE=${4:?--restore-backup needs a backup file name}; fi
ENV_FILE=${PC_ENV_FILE:-deploy/$ENVIRONMENT.env}
REPO=${PC_IMAGE_REPO:-$(grep -E '^PC_IMAGE_REPO=' "$ENV_FILE" | cut -d= -f2- || true)}
REPO=${REPO:-property-check}
VERIFY_SECONDS=${PC_VERIFY_SECONDS:-90}
CURRENT=$(cat "$STATE/current" 2>/dev/null || true)

log() { printf '%s rollback[%s]: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$ENVIRONMENT" "$*"; }
compose() { PC_IMAGE="$REPO:$1" PC_RELEASE="$1" docker compose -p "property-check-$ENVIRONMENT" \
            -f docker-compose.yml -f "deploy/compose.$ENVIRONMENT.yml" \
            --env-file "$ENV_FILE" "${@:2}"; }

LOCK="$STATE/lock"
mkdir -p "$STATE"
mkdir "$LOCK" 2>/dev/null || { echo "a deployment is running (remove $LOCK if it isn't)" >&2; exit 3; }
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT
docker image inspect "$REPO:$TAG" >/dev/null 2>&1 || docker pull "$REPO:$TAG" >/dev/null

if [ -n "$RESTORE" ]; then
  if [ "${PC_CONFIRM:-}" != yes ]; then
    printf 'Restore %s into a fresh database and run %s on it? Writes after that backup will not be in it. [yes/N] ' "$RESTORE" "$TAG"
    read -r answer; [ "$answer" = yes ] || { echo "cancelled"; exit 1; }
  fi
  KEPT="property_check_before_restore_$(date -u +%Y%m%d%H%M%S)"
  log "verifying $RESTORE (test restore into a scratch database) before touching anything"
  compose "$TAG" run --rm --no-deps -T backup property-check backup verify "$RESTORE" >/dev/null \
    || { log "backup $RESTORE is missing, unreadable or fails its checks; nothing changed"; exit 4; }
  log "stopping app, worker and backup"
  compose "$TAG" stop app worker backup >/dev/null
  psql_admin() { compose "$TAG" exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres "$@"' -- "$@"; }
  log "keeping the current database as $KEPT"
  psql_admin -c "ALTER DATABASE property_check RENAME TO $KEPT" >/dev/null
  psql_admin -c "CREATE DATABASE property_check OWNER pc_owner" >/dev/null
  psql_admin -c "REVOKE ALL ON DATABASE property_check FROM PUBLIC; GRANT CONNECT ON DATABASE property_check TO pc_owner, pc_app, pc_backup" >/dev/null
  psql_admin -d property_check -c "ALTER SCHEMA public OWNER TO pc_owner; REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO pc_app, pc_backup; CREATE EXTENSION IF NOT EXISTS pg_stat_statements" >/dev/null
  psql_admin -d property_check -c "ALTER DEFAULT PRIVILEGES FOR ROLE pc_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO pc_app; ALTER DEFAULT PRIVILEGES FOR ROLE pc_owner IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO pc_app" >/dev/null
  log "restoring $RESTORE as pc_owner"
  # The URL (with the owner password) goes through the environment, never a command line.
  PC_RESTORE_TARGET="postgresql+psycopg://pc_owner:$(grep -E '^PC_DB_OWNER_PASSWORD=' "$ENV_FILE" | cut -d= -f2-)@db/property_check"
  export PC_RESTORE_TARGET
  if ! compose "$TAG" run --rm --no-deps -T -e PC_RESTORE_TARGET \
        backup property-check backup restore "$RESTORE" --target-env PC_RESTORE_TARGET; then
    log "restore failed: putting the original database back"
    psql_admin -c "DROP DATABASE property_check WITH (FORCE)" >/dev/null
    psql_admin -c "ALTER DATABASE $KEPT RENAME TO property_check" >/dev/null
    compose "${CURRENT:-$TAG}" up -d --quiet-pull --no-deps app worker backup >/dev/null
    exit 5
  fi
  # Restored tables are owned by pc_owner; give the app its row-level rights on them.
  psql_admin -d property_check -c "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO pc_app; GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO pc_app" >/dev/null
  log "restored; the previous database is kept as $KEPT (drop it once you no longer need it)"
fi

log "starting $REPO:$TAG (was ${CURRENT:-none})"
compose "$TAG" up -d --quiet-pull --no-deps app worker backup >/dev/null
compose "$TAG" up -d --quiet-pull --no-deps proxy >/dev/null || true
SITE=$(grep -E '^PC_SITE_ADDRESS=' "$ENV_FILE" | cut -d= -f2- || true)
proxy_ok() {   # through TLS for a local test site; for a real domain, that the proxy is running
  if [ "${SITE:-localhost}" = localhost ]; then
    compose "$TAG" exec -T proxy wget -q -O /dev/null --no-check-certificate https://localhost/healthz >/dev/null 2>&1
  else
    [ "$(compose "$TAG" ps --status running -q proxy | wc -l | tr -d ' ')" = 1 ]
  fi
}
deadline=$((SECONDS + VERIFY_SECONDS))
until compose "$TAG" exec -T app python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=3).status == 200 else 1)" >/dev/null 2>&1 \
      && proxy_ok; do
  if [ $SECONDS -ge $deadline ]; then log "$TAG is not ready after ${VERIFY_SECONDS}s"; exit 6; fi
  sleep 3
done
[ -n "$CURRENT" ] && [ "$CURRENT" != "$TAG" ] && echo "$CURRENT" > "$STATE/previous"
echo "$TAG" > "$STATE/current"
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) rolled back to $TAG (was ${CURRENT:-none})${RESTORE:+ with database restore from $RESTORE}" >> "$STATE/history"
log "rolled back to $TAG: healthy"
