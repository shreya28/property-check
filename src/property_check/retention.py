"""
Retention: apply the policy's retention rules, or preview what they would do.

What a run can ever do (the data inventory in governance.py fixes this, whatever the policy says):
- search history, report access history, sign-in events (rows in audit_log): blank the personal
  content (query, outcome, IP, reference). The audit entry itself stays: who, when, role, purpose,
  action. A database trigger allows only this, only inside a declared run, only once per entry.
- uploaded documents: delete (optionally archive first) once the privacy request has been closed
  for the period.
- everything else (official source records, derived matching records, review decisions, privacy
  requests, the administrative audit trail): never changed. Records past their review date are
  counted so a person can review them with counsel.

Users or categories under a legal hold are skipped and counted as held back. Every run, preview or
execute, is stored in retention_runs and audited.
"""
import hashlib
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from . import audit, secretstore
from .governance import CATEGORIES, Policy
from .models import (AuditEntry, LegalHold, PrivacyRequest, RetentionRun, ReviewDecision, SourceRecord,
                     UploadedDocument, User)

REDACTED = "[redacted]"
CLOSED = ("resolved", "rejected", "withdrawn")


class RetentionError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def active_holds(session: Session) -> tuple[set, set]:
    users, cats = set(), set()
    for h in session.scalars(select(LegalHold).where(LegalHold.released_at.is_(None))):
        (users.add(h.user_id) if h.user_id else cats.add(h.category))
    return users, cats


def _audit_rows(session: Session, cat, cutoff):
    return select(AuditEntry.id, AuditEntry.user_id).where(
        AuditEntry.action.in_(cat.audit_actions), AuditEntry.at < cutoff, AuditEntry.redacted_at.is_(None))


def _doc_rows(cutoff):
    return (select(UploadedDocument.id, PrivacyRequest.requester_id)
            .join(PrivacyRequest, PrivacyRequest.id == UploadedDocument.request_id)
            .where(PrivacyRequest.status.in_(CLOSED), PrivacyRequest.closed_at < cutoff))


def _review_due(session: Session, key: str, cutoff) -> int:
    q = {
        "review_decisions": select(func.count()).select_from(ReviewDecision).where(ReviewDecision.created_at < cutoff),
        "privacy_requests": select(func.count()).select_from(PrivacyRequest).where(
            PrivacyRequest.status.in_(CLOSED), PrivacyRequest.closed_at < cutoff),
        "source_records": select(func.count()).select_from(SourceRecord).where(
            SourceRecord.is_latest.is_(False), SourceRecord.ingested_at < cutoff),
        "admin_audit": select(func.count()).select_from(AuditEntry).where(
            AuditEntry.at < cutoff, AuditEntry.action.not_in(
                [a for c in CATEGORIES.values() for a in c.audit_actions])),
    }.get(key)
    return session.scalar(q) or 0 if q is not None else 0


def plan(session: Session, policy: Policy, now: datetime | None = None) -> dict:
    """What each rule would do now. Read-only."""
    now = now or _now()
    held_users, held_cats = active_holds(session)
    out = {}
    for key, rule in policy.retention.items():
        cat = CATEGORIES[key]
        cutoff = now - timedelta(days=rule.days) if rule.days else None
        item = {"label": cat.label, "classification": cat.classification, "action": rule.action,
                "days": rule.days, "cutoff": cutoff.isoformat() if cutoff else None, "eligible": 0,
                "held_back": 0, "review_due": 0, "note": cat.legal_note}
        if rule.action == "retain":
            item["review_due"] = _review_due(session, key, cutoff) if cutoff else 0
        elif key in held_cats:
            rows = _rows(session, key, cat, cutoff)
            item["held_back"] = len(rows)
            item["note"] = "Whole category under legal hold; nothing will change."
        else:
            rows = _rows(session, key, cat, cutoff)
            held = [r for r in rows if r[1] in held_users]
            item["eligible"], item["held_back"] = len(rows) - len(held), len(held)
        out[key] = item
    return out


def _rows(session: Session, key, cat, cutoff) -> list:
    if cat.audit_actions:
        return session.execute(_audit_rows(session, cat, cutoff)).all()
    if key == "uploaded_documents":
        return session.execute(_doc_rows(cutoff)).all()
    return []


# ---------------------------------------------------------------- archives
def archive_key() -> bytes | None:
    k = (secretstore.get("PC_ARCHIVE_KEY") or "").strip()
    return k.encode() if k else None


def archive_dir() -> Path:
    return Path(os.environ.get("PC_ARCHIVE_DIR", "archives"))


def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, bytes):
        import base64
        return base64.b64encode(v).decode()
    if hasattr(v, "hex") and not isinstance(v, (int, float, str)):
        return str(v)
    return v


def write_archive(run_id: int, key: str, rows: list[dict]) -> dict:
    """Encrypt rows (Fernet: AES-128-CBC + HMAC-SHA256) into an archive file readable only by its owner."""
    from cryptography.fernet import Fernet
    secret = archive_key()
    if not secret:
        raise RetentionError("PC_ARCHIVE_KEY is not set, so nothing can be archived. Generate one with "
                             "`property-check privacy archive-key` and keep it in a secrets manager.")
    blob = "\n".join(json.dumps({k: _jsonable(v) for k, v in r.items()}, sort_keys=True) for r in rows).encode()
    token = Fernet(secret).encrypt(blob)
    d = archive_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"retention-{run_id:05d}-{key}.jsonl.fernet"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(token)
    return {"file": path.name, "records": len(rows), "sha256": hashlib.sha256(token).hexdigest()}


def read_archive(path: str | Path) -> list[dict]:
    from cryptography.fernet import Fernet
    secret = archive_key()
    if not secret:
        raise RetentionError("PC_ARCHIVE_KEY is not set.")
    data = Fernet(secret).decrypt(Path(path).read_bytes())
    return [json.loads(line) for line in data.decode().splitlines() if line]


# ---------------------------------------------------------------- runs
def run(session: Session, policy: Policy, policy_version: int, *, execute: bool, note: str = "",
        actor: str = "system", user: User | None = None, request=None) -> RetentionRun:
    """
    Preview (execute=False) or apply the retention rules. The caller commits; on any error the
    caller must roll back, so a failed run changes nothing.
    """
    note = (note or "").strip()
    if execute and not note:
        raise RetentionError("Say why this retention run is happening (for example, the scheduled monthly run).")
    session.execute(text("SELECT pg_advisory_xact_lock(7303)"))
    row = RetentionRun(mode="execute" if execute else "preview", triggered_by=actor[:254], note=note[:1000],
                       policy_version=policy_version)
    session.add(row)
    session.flush()
    now = _now()
    results = plan(session, policy, now)
    if execute:
        session.execute(text("SELECT set_config('pc.redaction', :v, true)"), {"v": f"retention:{row.id}"})
        held_users, held_cats = active_holds(session)
        for key, item in results.items():
            rule = policy.retention[key]
            item["done"] = 0
            if rule.action == "retain" or key in held_cats or not item["eligible"]:
                continue
            cat = CATEGORIES[key]
            cutoff = now - timedelta(days=rule.days)
            ids = [i for i, uid in _rows(session, key, cat, cutoff) if uid not in held_users]
            if rule.action.startswith("archive_"):
                model = AuditEntry if cat.audit_actions else UploadedDocument
                full = [{c.name: getattr(r, c.name) for c in model.__table__.columns}
                        for r in session.scalars(select(model).where(model.id.in_(ids)).order_by(model.id))]
                if model is UploadedDocument:   # documents in object storage are archived with their bytes
                    from . import docstore
                    for r, rowobj in zip(full, session.scalars(select(model).where(model.id.in_(ids))
                                                                  .order_by(model.id))):
                        if r.get("content") is None and r.get("storage_key"):
                            r["content"] = docstore.get(rowobj)
                item["archive"] = write_archive(row.id, key, full)
            if cat.audit_actions:
                res = session.execute(
                    update(AuditEntry).where(AuditEntry.id.in_(ids), AuditEntry.redacted_at.is_(None))
                    .values(query=REDACTED, outcome=REDACTED, client_ip="", redacted_at=now,
                            details=AuditEntry.details.op("-")(text("ARRAY['reference', 'query']")))
                    .execution_options(synchronize_session=False))
            else:
                from sqlalchemy import delete
                keys = list(session.scalars(select(UploadedDocument.storage_key)
                                            .where(UploadedDocument.id.in_(ids), UploadedDocument.storage_key.isnot(None))))
                res = session.execute(delete(UploadedDocument).where(UploadedDocument.id.in_(ids))
                                      .execution_options(synchronize_session=False))
                if keys:   # remove the stored objects only once the row deletion has committed
                    from sqlalchemy import event

                    from . import docstore
                    event.listen(session, "after_commit", lambda _s, k=keys: docstore.delete_keys(k), once=True)
            item["done"] = res.rowcount
        session.execute(text("SELECT set_config('pc.redaction', '', true)"))
    row.results = results
    row.status = "succeeded"
    row.finished_at = _now()
    done = {k: v.get("done", 0) for k, v in results.items() if v.get("done")}
    audit.record(session, action="retention_executed" if execute else "retention_previewed", user=user,
                 purpose="privacy_admin", query=f"retention run {row.id} (policy v{policy_version})",
                 outcome=(("changed " + ", ".join(f"{k}: {n}" for k, n in done.items())) if done else
                          "no records changed") + (f" | note: {note}" if note else ""),
                 request=request, details={"run_id": row.id})
    return row
