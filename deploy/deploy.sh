#!/usr/bin/env bash
# Deploy (or update) Property Check with Docker Compose.
#
#   deploy/deploy.sh staging|production IMAGE_TAG
#
# Steps; any failure stops the deployment and leaves the running release untouched or restored:
#   1. lock          one deployment at a time per environment
#   2. preflight     the new image exists and its settings are valid for this environment (check-config)
#   3. backup        encrypted pre-deploy backup (skipped only on the very first deployment)
#   4. migrate       new image's migrations, one transaction, serialised by an advisory lock; if they
#                    fail nothing is applied and the old release keeps running
#   5. switch        start app, worker and backup on the new image
#   6. verify        /readyz inside the app container, /healthz through the TLS proxy
#   7. rollback      if verification fails: the previous image is started again (migrations are
#                    expand-only, so the previous release runs on the new schema; docs/DEPLOYMENT.md)
#
# Environment: PC_ENV_FILE (default deploy/<env>.env), PC_IMAGE_REPO (default from the env file, else
# property-check), PC_VERIFY_SECONDS (default 90). Production also needs PC_ALLOW_PRODUCTION=yes.
set -euo pipefail
cd "$(dirname "$0")/.."

ENVIRONMENT=${1:?usage: deploy/deploy.sh staging|production IMAGE_TAG}
TAG=${2:?usage: deploy/deploy.sh staging|production IMAGE_TAG}
case "$ENVIRONMENT" in staging|production) ;; *) echo "environment must be staging or production" >&2; exit 2;; esac
if [ "$ENVIRONMENT" = production ] && [ "${PC_ALLOW_PRODUCTION:-}" != yes ]; then
  echo "Production deployment is disabled until infrastructure and legal approvals exist (docs/DEPLOYMENT.md)." >&2
  exit 2
fi
ENV_FILE=${PC_ENV_FILE:-deploy/$ENVIRONMENT.env}
[ -f "$ENV_FILE" ] || { echo "missing $ENV_FILE (copy deploy/$ENVIRONMENT.env.example)" >&2; exit 2; }
REPO=${PC_IMAGE_REPO:-$(grep -E '^PC_IMAGE_REPO=' "$ENV_FILE" | cut -d= -f2- || true)}
REPO=${REPO:-property-check}
STATE=deploy/state/$ENVIRONMENT
VERIFY_SECONDS=${PC_VERIFY_SECONDS:-90}
mkdir -p "$STATE"
chmod 700 deploy/state "$STATE" 2>/dev/null || true

log() { printf '%s deploy[%s]: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$ENVIRONMENT" "$*"; }
compose() { PC_IMAGE="$REPO:$1" PC_RELEASE="$1" docker compose -p "property-check-$ENVIRONMENT" \
            -f docker-compose.yml -f "deploy/compose.$ENVIRONMENT.yml" \
            --env-file "$ENV_FILE" "${@:2}"; }

# 1. lock (mkdir is atomic on every platform)
LOCK="$STATE/lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "another deployment is running (remove $LOCK if it isn't)" >&2; exit 3
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

CURRENT=$(cat "$STATE/current" 2>/dev/null || true)
log "deploying $REPO:$TAG (current: ${CURRENT:-none})"

# 2. preflight
if ! docker image inspect "$REPO:$TAG" >/dev/null 2>&1; then
  docker pull "$REPO:$TAG" >/dev/null || { log "image $REPO:$TAG not found"; exit 4; }
fi
compose "$TAG" run --rm --no-deps -T migrate property-check check-config >/dev/null \
  || { log "preflight failed: settings are unsafe or invalid for $ENVIRONMENT (run check-config)"; exit 4; }
log "preflight ok"

SITE=$(grep -E '^PC_SITE_ADDRESS=' "$ENV_FILE" | cut -d= -f2- || true)
proxy_ok() {   # through TLS for a local test site; for a real domain, that the proxy is running
  if [ "${SITE:-localhost}" = localhost ]; then
    compose "$1" exec -T proxy wget -q -O /dev/null --no-check-certificate https://localhost/healthz >/dev/null 2>&1
  else
    [ "$(compose "$1" ps --status running -q proxy | wc -l | tr -d ' ')" = 1 ]
  fi
}
wait_ready() {   # $1 = tag; app readiness inside the container, then the proxy
  local tag=$1 deadline=$((SECONDS + VERIFY_SECONDS))
  while [ $SECONDS -lt $deadline ]; do
    if compose "$tag" exec -T app python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=3).status == 200 else 1)" >/dev/null 2>&1 \
       && proxy_ok "$tag"; then
      return 0
    fi
    sleep 3
  done
  return 1
}

# 3. backup (needs a running database with an existing release)
compose "$TAG" up -d --quiet-pull db >/dev/null
if [ -n "$CURRENT" ]; then
  compose "$CURRENT" run --rm --no-deps -T backup property-check backup create --label "pre-deploy-${TAG//[^a-zA-Z0-9-]/-}" \
    || { log "pre-deploy backup failed; nothing changed"; exit 5; }
  log "pre-deploy backup done"
fi

# 4. migrate (all-or-nothing)
if ! compose "$TAG" run --rm -T migrate; then
  log "migration failed; no schema change applied, ${CURRENT:-nothing} still running"; exit 6
fi
log "migrations applied"

# 5. switch. From here on no failure may end the script before the rollback below (set -e is not
# relied on): a container that won't start is just a failed verification.
switched=yes
compose "$TAG" up -d --quiet-pull --no-deps --remove-orphans app worker backup >/dev/null || switched=no
# --no-deps: the proxy must not wait for (or be blocked by) the app's health; it retries upstreams itself.
compose "$TAG" up -d --quiet-pull --no-deps proxy >/dev/null || switched=no

# 6. verify, 7. rollback
if [ "$switched" = yes ] && wait_ready "$TAG"; then
  [ -n "$CURRENT" ] && [ "$CURRENT" != "$TAG" ] && echo "$CURRENT" > "$STATE/previous"
  echo "$TAG" > "$STATE/current"
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) deployed $TAG (was ${CURRENT:-none})" >> "$STATE/history"
  log "deployed $TAG: healthy"
  exit 0
fi
log "verification failed for $TAG within ${VERIFY_SECONDS}s"
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) FAILED $TAG (kept ${CURRENT:-none})" >> "$STATE/history"
if [ -n "$CURRENT" ]; then
  log "rolling back to $CURRENT"
  compose "$CURRENT" up -d --quiet-pull --no-deps app worker backup >/dev/null || true
  compose "$CURRENT" up -d --quiet-pull --no-deps proxy >/dev/null || true
  if wait_ready "$CURRENT"; then
    log "rolled back to $CURRENT: healthy"
  else
    log "ROLLBACK TO $CURRENT IS NOT HEALTHY: follow docs/DEPLOYMENT.md 'Restore a backup'"
  fi
else
  log "first deployment failed; stopping app and worker"
  compose "$TAG" stop app worker backup >/dev/null || true
fi
exit 7
