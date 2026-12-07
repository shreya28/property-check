"""
Sync engine: drives any connector through one transactional sync, and runs queued
syncs in the background worker.

A sync of one source:
  1. Records a SyncRun (visible in the dashboard while it runs).
  2. Takes a per-source advisory lock, so two syncs of one source never overlap.
  3. Pulls pages from the connector, starting at the stored cursor (incremental).
  4. Blocks the whole import if the source's fields changed (SchemaChangeError).
  5. Validates every record; invalid ones are rejected with field-level reasons.
     If more than MAX_REJECT_RATIO of a batch is invalid, nothing is imported.
  6. Stores each record as evidence: a new version only when its content changed;
     identical re-imports are no-ops; old versions are never modified.
  7. Recomputes the derived tables in the same transaction, then commits.
  8. Updates the source's status, freshness and cursor. Failures that a retry can fix
     queue a retry with exponential backoff.

Logs carry counts and source names only, never record contents or credentials.
"""
import hashlib
import json
import logging
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import db
from .config import get_settings
from .connectors import registry
from .connectors.base import (ConfigError, Connector, ConnectorError, CorruptImportError, Meter,
                              SchemaChangeError, redact)
from .models import SourceRecord, SourceStatus, SyncRejection, SyncRun

log = logging.getLogger("property_check.sync")

MAX_REJECT_RATIO = 0.2          # refuse a batch if more than this share of records is invalid...
MIN_RECORDS_FOR_RATIO = 10      # ...once it has at least this many records
MAX_AUTO_RETRIES = 3
RETRY_BASE_MINUTES = 2
MAX_STORED_REJECTIONS = 500
RUN_TIMEOUT = timedelta(hours=1)


class AlreadyQueued(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def content_hash(payload: dict) -> str:
    # Must match migrations/versions/0002 _hash().
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def _lock_key(source: str) -> int:
    return int.from_bytes(hashlib.sha256(f"sync:{source}".encode()).digest()[:8], "big", signed=True)


@dataclass
class Counts:
    processed: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    rejected: int = 0


def _status_row(s: Session, source: str) -> SourceStatus:
    st = s.get(SourceStatus, source)
    if st is None:
        st = SourceStatus(source=source, status="never_synced", cursors={}, pending_schema={},
                          consecutive_failures=0)
        s.add(st)
        s.flush()
    return st


def _outcome(run: SyncRun) -> dict:
    return {"run_id": run.id, "source": run.source, "status": run.status, "processed": run.processed,
            "inserted": run.inserted, "updated": run.updated, "unchanged": run.unchanged,
            "rejected": run.rejected, "error": run.error_summary}


# ---------------------------------------------------------------- queue
def enqueue(s: Session, source: str, *, trigger: str, user_id=None, force: bool = False,
            delay_seconds: float = 0, attempt: int = 1) -> SyncRun:
    registry.get(source)  # unknown source -> KeyError
    active = s.scalar(select(SyncRun.id).where(SyncRun.source == source,
                                               SyncRun.status.in_(("queued", "running"))).limit(1))
    if active:
        raise AlreadyQueued(f"A sync of {source} is already queued or running.")
    run = SyncRun(source=source, trigger=trigger, status="queued", requested_by=user_id, force=force,
                  attempt=attempt, next_attempt_at=_now() + timedelta(seconds=delay_seconds), details={})
    s.add(run)
    s.flush()
    return run


# ---------------------------------------------------------------- one sync
def run_sync(source: str, *, trigger: str = "cli", user_id=None, force: bool = False, data_dir=None,
             force_kind: str | None = None, connector: Connector | None = None, run_id: int | None = None,
             recompute: bool = True) -> dict:
    spec = registry.get(source)
    config_error: ConnectorError | None = None
    kind = ""

    with db.session() as s:
        run = s.get(SyncRun, run_id) if run_id else None
        if run is None:
            run = SyncRun(source=source, trigger=trigger, status="running", requested_by=user_id, force=force,
                          details={})
            s.add(run)
        run.status, run.started_at = "running", _now()
        st = _status_row(s, source)
        if connector is None:
            try:
                cfg = registry.config_for(spec, data_dir=data_dir, force_kind=force_kind)
                kind = cfg.kind
                connector = registry.build_connector(spec, cfg)
                if connector is not None:
                    connector.check()
                elif cfg.kind == "api":
                    raise ConfigError(f"{source}: API access is not configured. The source stays disabled "
                                      "until official access is granted and PC_" f"{source}_API_BASE_URL is set.")
            except ConnectorError as e:   # config, cost approval or anything else: never leave a run stuck
                config_error, connector = e, None
        kind = connector.kind if connector else kind
        if (connector is not None and type(getattr(connector, "meter", None)) is Meter
                and connector.config.limits is not None):
            from .usage import DbMeter   # every API call is rate-limited, quota-checked and counted
            connector.meter = DbMeter(source, connector.config.limits)
        s.flush()
        run.connector_kind = st.connector_kind = kind
        st.last_attempt_at, st.last_run_id = _now(), run.id
        if connector is None:
            run.status, run.finished_at = "skipped", _now()
            run.error_summary = redact(str(config_error)) if config_error else f"{source} is disabled."
            st.status = "not_configured" if config_error else "disabled"
            st.last_error = run.error_summary if config_error else None
            s.commit()
            return _outcome(run)
        cursor = None if (force or run.force) else (st.cursors or {}).get(kind)
        run.cursor_before = cursor
        accepted = frozenset(st.accepted_fields or [])
        st.status = "running"
        s.commit()
        run_id = run.id

    counts, rejections = Counts(), []
    try:
        with db.session() as w:
            if not w.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _lock_key(source)}):
                return _finish_skipped(run_id, source, "Another sync of this source is running.")
            changed = _ingest(w, spec, connector, cursor, accepted, run_id, counts, rejections)
            if (counts.processed >= MIN_RECORDS_FOR_RATIO
                    and counts.rejected / counts.processed > MAX_REJECT_RATIO):
                raise CorruptImportError(
                    f"{source}: {counts.rejected} of {counts.processed} records failed validation, "
                    f"above the {int(MAX_REJECT_RATIO * 100)}% limit. Nothing was imported.")
            if recompute and changed and spec.feeds:
                from .pipeline import MatchingVersionError
                from .pipeline import recompute as do_recompute
                try:
                    with w.begin_nested():
                        do_recompute(w)
                except MatchingVersionError as e:
                    # Keep the imported evidence; re-matching waits for an explicit activation.
                    log.warning("%s imported, matching paused: %s", source, e)
            w.commit()
    except Exception as e:  # noqa: BLE001  (every failure must be recorded, not just connector errors)
        return _finish_failed(run_id, source, e, connector, counts)
    return _finish_ok(run_id, spec, connector, counts, rejections)


def record_problems(schema, raw, row: dict, columns, seen: set) -> list[str]:
    """Why a record would be rejected (empty = valid). Shared by syncs and the evaluation harness."""
    reasons = schema.validate(row, columns)
    if raw.ref and len(raw.ref) > 64:
        reasons.append("record ID is longer than 64 characters")
    if raw.ref and raw.ref in seen:
        reasons.append("record ID appears more than once in this import")
    if not raw.ref and not reasons:
        reasons.append(f"{schema.key}: missing record ID")
    return reasons


def _ingest(w: Session, spec, conn: Connector, cursor, accepted: frozenset, run_id, counts: Counts,
            rejections) -> bool:
    """
    Schema rule: a page is blocked if a required field is missing, or if it carries a field
    that is neither in the schema nor approved by an administrator. Optional fields may be absent.
    """
    schema, changed, seen = spec.schema, False, set()
    for page in conn.pages(cursor):
        diff = schema.diff(page.columns)
        unknown = [c for c in diff.unexpected if c not in accepted]
        if diff.missing or unknown:
            parts = []
            if diff.missing:
                parts.append("missing required " + ", ".join(diff.missing))
            if unknown:
                parts.append("new " + ", ".join(unknown))
            raise SchemaChangeError(
                f"{spec.source}: the source's fields changed ({'; '.join(parts)}). "
                "Import blocked until an administrator reviews it.",
                fingerprint=schema.fingerprint(page.columns), missing=diff.missing, unexpected=unknown,
                acceptable=not diff.missing)
        conn.last_columns = page.columns
        valid = []
        for raw in page.records:
            counts.processed += 1
            row = conn.normalize(raw)
            reasons = record_problems(schema, raw, row, page.columns, seen)
            if reasons:
                counts.rejected += 1
                if len(rejections) < MAX_STORED_REJECTIONS:
                    rejections.append({"row_number": raw.row_number, "source_ref": (raw.ref or "")[:64],
                                       "reasons": reasons})
                continue
            seen.add(raw.ref)
            valid.append((raw, row))
        changed |= _store(w, spec.source, valid, run_id, counts)
    return changed


def _store(w: Session, source: str, valid, run_id: int, counts: Counts) -> bool:
    if not valid:
        return False
    existing = defaultdict(list)
    for sid, ref, h, latest, version in w.execute(
            select(SourceRecord.id, SourceRecord.source_ref, SourceRecord.content_hash, SourceRecord.is_latest,
                   SourceRecord.version)
            .where(SourceRecord.source == source, SourceRecord.source_ref.in_([r.ref for r, _ in valid]))):
        existing[ref].append((sid, h, latest, version))
    new_rows, changed = [], False
    for raw, row in valid:
        h = content_hash(raw.data)
        versions = existing.get(raw.ref, [])
        same = next((v for v in versions if v[1] == h), None)
        if same and same[2]:
            counts.unchanged += 1
            continue
        if versions:  # retire the current latest version (only the flag changes; the row stays)
            w.execute(update(SourceRecord).where(SourceRecord.source == source,
                                                 SourceRecord.source_ref == raw.ref,
                                                 SourceRecord.is_latest).values(is_latest=False))
        changed = True
        if same:  # the source reverted to content we already hold
            w.execute(update(SourceRecord).where(SourceRecord.id == same[0]).values(is_latest=True))
            counts.updated += 1
            continue
        new_rows.append({"source": source, "source_ref": raw.ref, "payload": raw.data, "normalized": row,
                         "content_hash": h, "version": max((v[3] for v in versions), default=0) + 1,
                         "is_latest": True, "sync_run_id": run_id, "source_updated_at": raw.updated_at})
        if versions:
            counts.updated += 1
        else:
            counts.inserted += 1
    for i in range(0, len(new_rows), 500):
        w.execute(insert(SourceRecord).values(new_rows[i:i + 500]))
    return changed


def _apply_counts(run: SyncRun, counts: Counts) -> None:
    for k, v in asdict(counts).items():
        setattr(run, k, v)


def _finish_ok(run_id, spec, conn: Connector, counts: Counts, rejections) -> dict:
    with db.session() as s:
        run, st = s.get(SyncRun, run_id), _status_row(s, spec.source)
        run.status, run.finished_at, run.cursor_after = "succeeded", _now(), conn.watermark
        _apply_counts(run, counts)
        for r in rejections:
            s.add(SyncRejection(sync_run_id=run_id, row_number=r["row_number"], source_ref=r["source_ref"],
                                reasons={"reasons": r["reasons"]}))
        st.status, st.last_success_at, st.consecutive_failures, st.last_error = "ok", _now(), 0, None
        st.cursors = {**(st.cursors or {}), conn.kind: conn.watermark}
        if conn.data_as_of:
            st.data_as_of = conn.data_as_of
        cols = getattr(conn, "last_columns", None)
        if cols:
            st.schema_fingerprint = spec.schema.fingerprint(cols)
        st.pending_schema, st.updated_at = {}, _now()
        s.commit()
        log.info("sync %s ok: %s", spec.source, asdict(counts))
        return _outcome(run)


def _finish_skipped(run_id, source, why) -> dict:
    with db.session() as s:
        run, st = s.get(SyncRun, run_id), _status_row(s, source)
        run.status, run.finished_at, run.error_summary = "skipped", _now(), why
        if st.status == "running":
            st.status = "ok" if st.last_success_at else "never_synced"
        s.commit()
        return _outcome(run)


def _finish_failed(run_id, source, e: Exception, conn: Connector | None, counts: Counts) -> dict:
    if isinstance(e, ConnectorError):
        msg = redact(str(e), conn.secrets() if conn else [])
    else:
        log.exception("unexpected error while syncing %s", source)
        msg = f"{source}: unexpected error ({type(e).__name__}). Details are in the server log."
    with db.session() as s:
        run, st = s.get(SyncRun, run_id), _status_row(s, source)
        run.finished_at, run.error_summary = _now(), msg
        run.status = "schema_blocked" if isinstance(e, SchemaChangeError) else "failed"
        run.details = {**(run.details or {}), "attempted": asdict(counts)}  # nothing was stored
        st.status = e.status if isinstance(e, ConnectorError) else "failed"
        st.last_error, st.consecutive_failures, st.updated_at = msg, (st.consecutive_failures or 0) + 1, _now()
        if isinstance(e, SchemaChangeError):
            st.pending_schema = {"fingerprint": e.fingerprint, "missing": e.missing, "unexpected": e.unexpected,
                                 "acceptable": e.acceptable, "detected_at": _now().isoformat(), "run_id": run_id}
            run.details["schema"] = st.pending_schema
        s.flush()
        if getattr(e, "retryable", False) and run.attempt <= MAX_AUTO_RETRIES:
            retry = enqueue(s, source, trigger="retry", user_id=run.requested_by, force=run.force,
                            attempt=run.attempt + 1,
                            delay_seconds=60 * RETRY_BASE_MINUTES * 2 ** (run.attempt - 1))
            run.details = {**run.details, "retry_run_id": retry.id}
        s.commit()
        log.warning("sync %s failed: %s", source, msg)
        return _outcome(run)


# ---------------------------------------------------------------- admin actions
def accept_schema(s: Session, source: str) -> SourceStatus:
    """Accept a blocked schema change as the new expected field set. Refused if required fields are missing."""
    st = s.get(SourceStatus, source)
    pending = (st.pending_schema or {}) if st else {}
    if not pending:
        raise ValueError(f"{source} has no blocked schema change to accept.")
    if not pending.get("acceptable"):
        raise ValueError(f"{source}'s new fields are missing required data ("
                         + ", ".join(pending.get("missing", [])) + "), so they can't be accepted. "
                         "The connector's field mapping or the source itself must be fixed.")
    st.accepted_fields = sorted(set(st.accepted_fields or []) | set(pending.get("unexpected", [])))
    st.pending_schema = {}
    st.status = "ok" if st.last_success_at else "never_synced"
    st.last_error, st.updated_at = None, _now()
    return st


# ---------------------------------------------------------------- background worker
def recover_abandoned(s: Session) -> int:
    """Mark runs left 'running' by a crashed worker as failed, so the source isn't stuck."""
    stale = s.scalars(select(SyncRun).where(SyncRun.status == "running",
                                            SyncRun.started_at < _now() - RUN_TIMEOUT)).all()
    for run in stale:
        run.status, run.finished_at = "failed", _now()
        run.error_summary = "Abandoned: the worker stopped before this sync finished."
        st = s.get(SourceStatus, run.source)
        if st and st.status == "running":
            st.status, st.last_error = "failed", run.error_summary
    s.commit()
    return len(stale)


def schedule_due(s: Session) -> list[int]:
    queued = []
    for spec in registry.specs():
        try:
            cfg = registry.config_for(spec)
        except ConfigError:
            continue
        if not cfg.enabled or cfg.sync_interval_minutes <= 0:
            continue
        st = s.get(SourceStatus, spec.source)
        last = st.last_attempt_at if st else None
        if last and _now() - last < timedelta(minutes=cfg.sync_interval_minutes):
            continue
        try:
            queued.append(enqueue(s, spec.source, trigger="schedule").id)
        except AlreadyQueued:
            pass
    s.commit()
    return queued


def claim_next(s: Session) -> SyncRun | None:
    run = s.scalars(select(SyncRun).where(SyncRun.status == "queued", SyncRun.next_attempt_at <= _now())
                    .order_by(SyncRun.next_attempt_at, SyncRun.id).with_for_update(skip_locked=True)
                    .limit(1)).first()
    if run is None:
        return None
    run.status, run.started_at = "running", _now()
    s.commit()
    return run


def work_once() -> dict | None:
    with db.session() as s:
        schedule_due(s)
        run = claim_next(s)
        if run is None:
            return None
        rid, source, trigger, force, user = run.id, run.source, run.trigger, run.force, run.requested_by
    from .observability import JOB_DURATION, JOBS
    t0 = time.monotonic()
    result = run_sync(source, run_id=rid, trigger=trigger, force=force, user_id=user)
    JOBS.labels(source, str(result.get("status", "unknown"))).inc()
    JOB_DURATION.labels(source).observe(time.monotonic() - t0)
    return result


def worker(poll_seconds: float | None = None, once: bool = False, stop=lambda: False) -> None:
    """Process queued and scheduled syncs. once=True drains what is due now, then returns.
    Checks in (worker_heartbeats) every loop and evaluates alerts every PC_ALERT_CHECK_MINUTES."""
    from . import ops
    poll = poll_seconds if poll_seconds is not None else get_settings().worker_poll_seconds
    name = ops.worker_name("sync-worker")
    alerts = ops.AlertTimer()
    with db.session() as s:
        recover_abandoned(s)
    while not stop():
        try:
            result = work_once()
        except Exception:   # one bad job must not kill the worker
            log.exception("sync worker: job failed unexpectedly")
            result = {"status": "failed"}
        try:
            ops.heartbeat(name, "sync-worker",
                          job_ok=None if result is None else result.get("status") in ("succeeded", "skipped"))
        except Exception as e:
            log.error("sync worker: heartbeat failed (%s)", type(e).__name__)
        if not once:
            alerts.tick()
        if result is None:
            if once:
                return
            time.sleep(poll)


# ---------------------------------------------------------------- read models
def freshness(s: Session) -> dict:
    out = {}
    for spec in registry.specs():
        if spec.feeds is None:
            continue
        st = s.get(SourceStatus, spec.source)
        out[spec.source] = {
            "title": spec.title, "status": st.status if st else "never_synced",
            "last_success_at": st.last_success_at.isoformat() if st and st.last_success_at else None,
            "data_as_of": st.data_as_of.isoformat() if st and st.data_as_of else None}
    return out


def usage_summary(s: Session, source: str, limits) -> dict:
    from .usage import summary
    return summary(s, source, limits)


def overview(s: Session) -> dict:
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    sources = []
    for spec in registry.specs():
        problem = None
        try:
            cfg = registry.config_for(spec)
            conn = registry.build_connector(spec, cfg)
            if conn is not None:
                conn.check()
        except ConfigError as e:
            problem, cfg = str(e), None
        st = s.get(SourceStatus, spec.source)
        last = s.get(SyncRun, st.last_run_id) if st and st.last_run_id else None
        active = s.scalars(select(SyncRun).where(SyncRun.source == spec.source,
                                                 SyncRun.status.in_(("queued", "running")))
                           .order_by(SyncRun.id.desc()).limit(1)).first()
        if st:
            status = st.status
        elif cfg is None or problem:
            status = "not_configured"
        elif not cfg.enabled:
            status = "disabled"
        else:
            status = "never_synced"
        sources.append({
            "source": spec.source, "title": spec.title, "feeds": spec.feeds,
            "connector": cfg.public() if cfg else None, "config_problem": problem,
            "status": status, "last_attempt_at": iso(st.last_attempt_at) if st else None,
            "last_success_at": iso(st.last_success_at) if st else None,
            "data_as_of": iso(st.data_as_of) if st else None,
            "consecutive_failures": st.consecutive_failures if st else 0,
            "last_error": st.last_error if st else None,
            "pending_schema": (st.pending_schema or None) if st else None,
            "accepted_fields": (st.accepted_fields or []) if st else [],
            "records": s.scalar(select(func.count()).select_from(SourceRecord)
                                .where(SourceRecord.source == spec.source, SourceRecord.is_latest)) or 0,
            "last_run": _outcome(last) | {"finished_at": iso(last.finished_at), "trigger": last.trigger}
            if last else None,
            "active_run": {"run_id": active.id, "status": active.status,
                           "next_attempt_at": iso(active.next_attempt_at), "trigger": active.trigger}
            if active else None,
            "usage": usage_summary(s, spec.source, cfg.limits) if cfg and cfg.kind == "api" else None,
            "permissions": spec.permissions})
    recent = s.scalars(select(SyncRun).order_by(SyncRun.id.desc()).limit(25)).all()
    return {"sources": sources, "recent_runs": [
        _outcome(r) | {"trigger": r.trigger, "attempt": r.attempt, "connector": r.connector_kind,
                       "created_at": iso(r.created_at), "finished_at": iso(r.finished_at)} for r in recent]}
