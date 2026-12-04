"""
Operational state: worker heartbeats, readiness, a snapshot for metrics and `property-check status`,
and alerts.

Alerts are evaluated by the sync worker every PC_ALERT_CHECK_MINUTES (and by `property-check alerts
check`, e.g. from cron). Each condition has a key; an alert is logged at ERROR/CRITICAL and, if
PC_ALERT_WEBHOOK_URL is set, POSTed as {"text": ...} (works with Slack/Mattermost/Rocket.Chat
incoming webhooks, ntfy, or any self-hosted receiver). A firing alert is re-sent at most every
hour, and a "resolved" message is sent when it clears. Messages contain counts, source names and
times only, never personal or property data.
"""
import json
import logging
import os
import socket
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text

from . import db
from .config import get_settings

log = logging.getLogger("property_check.ops")
RESEND_AFTER = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def worker_name(role: str) -> str:
    return f"{socket.gethostname()[:60]}:{os.getpid()}:{role}"


# ----------------------------------------------------------------------------------- heartbeats
def heartbeat(name: str, role: str, *, job_ok: bool | None = None) -> None:
    from sqlalchemy.dialects.postgresql import insert

    from .models import WorkerHeartbeat
    now = _now()
    values = {"name": name, "role": role, "release": get_settings().release[:64], "last_beat_at": now}
    update = {"last_beat_at": now, "release": values["release"]}
    if job_ok is not None:
        values.update(jobs_done=1 if job_ok else 0, jobs_failed=0 if job_ok else 1, last_job_at=now)
        col = WorkerHeartbeat.jobs_done if job_ok else WorkerHeartbeat.jobs_failed
        update[col.key] = col + 1
        update["last_job_at"] = now
    with db.session() as s:
        s.execute(insert(WorkerHeartbeat).values(**values)
                  .on_conflict_do_update(index_elements=["name"], set_=update))
        # Forget workers that stopped more than a day ago (restarts get new pids).
        s.execute(text("DELETE FROM worker_heartbeats WHERE last_beat_at < now() - interval '1 day'"))
        s.commit()


# ------------------------------------------------------------------------------------- snapshot
def snapshot() -> dict:
    """Everything monitoring needs, from one short database session. No personal data."""
    from . import backup
    from .models import SourceStatus, SyncRun, WorkerHeartbeat
    now = _now()
    with db.session() as s:
        workers = [{"name": w.name, "role": w.role, "release": w.release,
                    "age_seconds": round((now - w.last_beat_at).total_seconds()),
                    "jobs_done": w.jobs_done, "jobs_failed": w.jobs_failed}
                   for w in s.scalars(select(WorkerHeartbeat).order_by(WorkerHeartbeat.name))]
        sources = [{"source": st.source, "status": st.status, "consecutive_failures": st.consecutive_failures,
                    "seconds_since_success": (round((now - st.last_success_at).total_seconds())
                                              if st.last_success_at else None)}
                   for st in s.scalars(select(SourceStatus).order_by(SourceStatus.source))]
        jobs = dict(s.execute(select(SyncRun.status, func.count()).where(SyncRun.status.in_(("queued", "running")))
                              .group_by(SyncRun.status)).all())
        alerts = s.scalar(text("SELECT count(*) FROM ops_alerts WHERE resolved_at IS NULL")) or 0
    newest = backup.newest()
    return {"workers": workers, "sources": sources, "jobs": {k: jobs.get(k, 0) for k in ("queued", "running")},
            "open_alerts": alerts,
            "backup_age_seconds": round((now - newest["created_at_dt"]).total_seconds()) if newest else None}


# ------------------------------------------------------------------------------ database health
def db_stats(top: int = 5) -> dict:
    """Server-side health. pg_stat_statements text is normalised ($1 placeholders), so no values appear."""
    with db.session() as s:
        conns = dict(s.execute(text("SELECT coalesce(state, 'other'), count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() GROUP BY 1")).all())
        row = s.execute(text(
            "SELECT pg_database_size(current_database()), "
            "round(100.0 * blks_hit / nullif(blks_hit + blks_read, 0), 2), xact_commit, xact_rollback, deadlocks "
            "FROM pg_stat_database WHERE datname = current_database()")).one()
        longest = s.scalar(text("SELECT coalesce(extract(epoch FROM max(now() - xact_start)), 0) FROM pg_stat_activity "
                                "WHERE datname = current_database() AND state <> 'idle' AND pid <> pg_backend_pid()"))
        max_conn = int(s.scalar(text("SHOW max_connections")))
        statements = []
        if s.scalar(text("SELECT count(*) FROM pg_extension WHERE extname = 'pg_stat_statements'")):
            try:
                statements = [{"calls": r[0], "mean_ms": round(r[1], 2), "total_s": round(r[2] / 1000, 1),
                               "query": " ".join(r[3].split())[:160]}
                              for r in s.execute(text(
                                  "SELECT calls, mean_exec_time, total_exec_time, query FROM pg_stat_statements "
                                  "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                                  "ORDER BY mean_exec_time DESC LIMIT :n"), {"n": top})]
            except Exception:
                s.rollback()
    return {"connections": conns, "max_connections": max_conn, "size_bytes": row[0],
            "cache_hit_pct": float(row[1]) if row[1] is not None else None, "commits": row[2],
            "rollbacks": row[3], "deadlocks": row[4], "longest_transaction_s": round(float(longest or 0), 1),
            "slowest_statements": statements}


# ------------------------------------------------------------------------------------ readiness
def readiness() -> tuple[bool, dict]:
    """Can this instance serve traffic? Check names and ok/fail only: no error text leaves the server."""
    from . import mfa
    from .cli import latest_revision
    s = get_settings()
    checks: dict[str, str] = {}
    try:
        with db.session() as session:
            session.execute(text("SET LOCAL statement_timeout = 2000"))
            session.execute(text("SELECT 1"))
            head = session.scalar(text("SELECT version_num FROM alembic_version"))
        checks["database"] = "ok"
        checks["migrations"] = "ok" if head == latest_revision() else "pending"
    except Exception as e:
        log.warning("readiness: database check failed (%s)", type(e).__name__)
        checks["database"] = "fail"
    if s.mfa_roles:
        checks["mfa_keys"] = "ok" if mfa.available() else "missing"
    if s.document_storage == "s3":
        from . import docstore
        checks["document_storage"] = "ok" if docstore.healthy() else "fail"
    ready = all(v == "ok" for v in checks.values())
    return ready, checks


# --------------------------------------------------------------------------------------- alerts
def _conditions() -> list[tuple[str, str, str]]:
    """(key, severity, message) for every problem now. Counts, names and times only."""
    from . import ratelimit
    s = get_settings()
    out = []
    snap = snapshot()
    stale = [w for w in snap["workers"] if w["role"] == "sync-worker"
             and w["age_seconds"] > s.alert_worker_stale_minutes * 60]
    alive = [w for w in snap["workers"] if w["role"] == "sync-worker"
             and w["age_seconds"] <= s.alert_worker_stale_minutes * 60]
    if snap["workers"] and not alive:
        out.append(("worker_down", "critical", f"No background worker has checked in for "
                    f"{s.alert_worker_stale_minutes} minutes ({len(stale)} stale). Syncs are not running."))
    for src in snap["sources"]:
        if src["consecutive_failures"] >= s.alert_sync_failures:
            out.append((f"sync_failing:{src['source']}", "warning",
                        f"{src['source']} sync has failed {src['consecutive_failures']} times in a row."))
    if snap["jobs"].get("queued", 0) >= 20:
        out.append(("sync_backlog", "warning", f"{snap['jobs']['queued']} sync jobs are waiting."))
    age = snap["backup_age_seconds"]
    if s.strict and (age is None or age > s.alert_backup_max_age_hours * 3600):
        out.append(("backup_stale", "critical", "No database backup in the last "
                    f"{s.alert_backup_max_age_hours} hours." if age is not None else "No database backup found."))
    errors = ratelimit.peek("ops:errors5xx", 300)
    if errors >= s.alert_error_burst:
        out.append(("server_errors", "critical", f"{errors} server errors in the last 5 minutes."))
    with db.session() as session:
        high = session.scalar(text("SELECT count(*) FROM audit_log WHERE purpose = 'security' "
                                   "AND details->>'severity' = 'high' AND at > now() - interval '15 minutes'")) or 0
    if high:
        out.append(("security_high", "warning", f"{high} high-severity security event(s) in the last 15 minutes. "
                    "See Security admin."))
    return out


def send(text_: str) -> bool:
    from . import secretstore
    url = secretstore.get("PC_ALERT_WEBHOOK_URL")
    if not url:
        return False
    if not url.startswith("https://") and get_settings().strict:
        log.error("PC_ALERT_WEBHOOK_URL must be https in staging and production; alert not sent")
        return False
    import httpx
    env = get_settings().environment
    try:
        r = httpx.post(url, json={"text": f"[Property Check {env}] {text_}"}, timeout=5)
        return r.status_code < 300
    except httpx.HTTPError as e:
        log.error("alert webhook failed (%s)", type(e).__name__)
        return False


def check_alerts(deliver=send) -> list[dict]:
    """Evaluate, record, notify. Returns what fired or resolved this time."""
    from sqlalchemy.dialects.postgresql import insert

    from .models import OpsAlert
    from .observability import ALERTS
    now = _now()
    current = {k: (sev, msg) for k, sev, msg in _conditions()}
    events = []
    with db.session() as s:
        open_ = {a.key: a for a in s.scalars(select(OpsAlert).where(OpsAlert.resolved_at.is_(None)))}
        for key, (sev, msg) in current.items():
            a = open_.get(key)
            if a is None:
                s.execute(insert(OpsAlert).values(key=key, severity=sev, message=msg, first_seen_at=now,
                                                  last_seen_at=now, resolved_at=None)
                          .on_conflict_do_update(index_elements=["key"], set_={
                              "severity": sev, "message": msg, "first_seen_at": now, "last_seen_at": now,
                              "resolved_at": None, "last_sent_at": None}))
                a = s.get(OpsAlert, key)
            a.severity, a.message, a.last_seen_at = sev, msg, now
            if a.last_sent_at is None or now - a.last_sent_at >= RESEND_AFTER:
                (log.critical if sev == "critical" else log.error)(
                    "ALERT %s: %s", key, msg, extra={"fields": {"event": "alert", "alert": key, "severity": sev}})
                ALERTS.labels(key.split(":")[0]).inc()
                deliver(f"{sev.upper()}: {msg}")
                a.last_sent_at = now
                events.append({"key": key, "state": "firing", "severity": sev, "message": msg})
        for key, a in open_.items():
            if key not in current:
                a.resolved_at = now
                log.warning("RESOLVED %s", key, extra={"fields": {"event": "alert_resolved", "alert": key}})
                deliver(f"RESOLVED: {a.message}")
                events.append({"key": key, "state": "resolved"})
        s.commit()
    return events


class AlertTimer:
    """Call tick() often; runs check_alerts at most every PC_ALERT_CHECK_MINUTES."""

    def __init__(self):
        self.next_at = 0.0

    def tick(self) -> None:
        if time.monotonic() < self.next_at:
            return
        self.next_at = time.monotonic() + get_settings().alert_check_minutes * 60
        try:
            check_alerts()
        except Exception as e:   # monitoring must never stop the worker
            log.error("alert check failed (%s)", type(e).__name__)


def status_report() -> str:
    ready, checks = readiness()
    snap = snapshot()
    s = get_settings()
    lines = [f"Property Check {s.release} ({s.environment}): {'ready' if ready else 'NOT READY'}",
             "  checks: " + ", ".join(f"{k}={v}" for k, v in checks.items())]
    for w in snap["workers"]:
        lines.append(f"  worker {w['name']} ({w['role']}, {w['release']}): last seen {w['age_seconds']}s ago, "
                     f"{w['jobs_done']} jobs ok, {w['jobs_failed']} failed")
    if not snap["workers"]:
        lines.append("  workers: none have checked in")
    for src in snap["sources"]:
        since = f"{src['seconds_since_success'] // 60} min ago" if src["seconds_since_success"] is not None else "never"
        lines.append(f"  source {src['source']}: {src['status']}, last success {since}, "
                     f"{src['consecutive_failures']} failures in a row")
    lines.append(f"  sync jobs: {snap['jobs']['queued']} queued, {snap['jobs']['running']} running")
    age = snap["backup_age_seconds"]
    lines.append(f"  newest backup: {f'{age // 3600} h {age % 3600 // 60} min ago' if age is not None else 'none'}")
    lines.append(f"  open alerts: {snap['open_alerts']}")
    try:
        d = db_stats()
        used = sum(d["connections"].values())
        lines.append(f"  database: {d['size_bytes'] / 1e6:.1f} MB, {used}/{d['max_connections']} connections "
                     f"({', '.join(f'{k} {v}' for k, v in d['connections'].items())}), cache hit "
                     f"{d['cache_hit_pct']}%, deadlocks {d['deadlocks']}, longest open transaction "
                     f"{d['longest_transaction_s']} s")
        for st in d["slowest_statements"]:
            lines.append(f"    {st['mean_ms']:>8} ms avg x{st['calls']}: {st['query']}")
        if not d["slowest_statements"]:
            lines.append("    (enable pg_stat_statements for per-statement timings: docs/DEPLOYMENT.md)")
    except Exception as e:
        lines.append(f"  database stats unavailable ({type(e).__name__})")
    return "\n".join(lines)


def json_status() -> str:
    ready, checks = readiness()
    try:
        stats = db_stats()
    except Exception:
        stats = None
    return json.dumps({"ready": ready, "checks": checks, **snapshot(), "database": stats}, indent=2, default=str)
