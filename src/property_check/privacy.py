"""
Privacy requests, documents, account erasure, incidents, legal holds, access review and the data
inventory. Every operation here adds an audit entry; callers commit.

Ground rules enforced here:
- Nothing in this module changes official source records. A correction to registry data is
  recorded and referred to the source department; the platform's copy is never edited.
- Erasure applies to the requester's own account and activity only, and is refused while a legal
  hold is active. Requests themselves are kept, so how each one was handled can be shown later.
- A request is visible only to the person who made it and to administrators.
"""
import base64
import binascii
import hashlib
import re
import secrets
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from . import audit
from .auth import hash_password
from .governance import CATEGORIES, CLASSIFICATIONS, OPEN_INCIDENT, OPEN_REQUEST, Policy
from .models import (INCIDENT_SEVERITIES, INCIDENT_STATUSES, REQUEST_KINDS, AccessReview, AuditEntry,
                     LegalHold, NoticeAcknowledgement, Organisation, PrivacyIncident, PrivacyIncidentEvent,
                     PrivacyRequest, PrivacyRequestEvent, Property, RecordLink, ReviewDecision, SourceRecord,
                     UploadedDocument, User, UserSession)
from .retention import REDACTED

MAX_DOC_BYTES = 5 * 1024 * 1024
MAX_DOCS_PER_REQUEST = 5
# Active PDF content (scripts, launch actions, embedded files, XFA forms). Defence in depth: downloads are
# also sent as attachments with nosniff and a sandbox CSP.
PDF_ACTIVE = re.compile(rb"/(?:JavaScript|JS|Launch|EmbeddedFile|RichMedia|XFA)\b")
DOC_TYPES = {b"%PDF-": "application/pdf", b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}
OUTCOMES = {
    "access": ("data_provided", "not_found"),
    "correction": ("corrected_account", "referred_to_source", "no_change"),
    "erasure": ("account_erased", "not_applicable_official_record", "refused_legal_obligation"),
    "grievance": ("addressed", "not_upheld"),
}
TRANSITIONS = {   # administrator moves
    "submitted": ("in_progress", "awaiting_requester", "resolved", "rejected"),
    "in_progress": ("awaiting_requester", "resolved", "rejected"),
    "awaiting_requester": ("in_progress", "resolved", "rejected"),
    "resolved": ("in_progress",),
    "rejected": ("in_progress",),
    "withdrawn": (),
}
CLOSED = ("resolved", "rejected", "withdrawn")
SOURCE_DEPARTMENTS = {
    "DORIS": "the Sub-Registrar office that registered the deed (Department of Revenue, GNCTD)",
    "DLRC": "the Tehsildar or revenue office that keeps the Record of Rights",
    "CERSAI": "the lender that filed the charge, which must modify or satisfy it on CERSAI",
    "MCA21": "the company, which must file the charge modification or satisfaction with the Registrar of Companies",
}


class PrivacyError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(s: str | None, field: str, maxlen: int, required: bool = True) -> str:
    s = (s or "").strip()
    if required and not s:
        raise PrivacyError(f"{field} is required.")
    if len(s) > maxlen:
        raise PrivacyError(f"{field} must be at most {maxlen} characters.")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", s):
        raise PrivacyError(f"{field} contains control characters.")
    return s


def _event(session, req, actor, kind, note="", from_status=None, to_status=None, visible=True):
    session.add(PrivacyRequestEvent(request_id=req.id, actor_id=actor.id if actor else None,
                                    actor_role=actor.role if actor else "system", kind=kind, note=note[:4000],
                                    from_status=from_status, to_status=to_status, visible_to_requester=visible))


def is_admin(user: User) -> bool:
    return user.role == "admin"


# ---------------------------------------------------------------- requests
def create_request(session: Session, policy: Policy, user: User, *, kind: str, subject: str, description: str,
                   source: str | None = None, source_ref: str | None = None, property_id: str | None = None,
                   request=None) -> PrivacyRequest:
    if kind not in REQUEST_KINDS:
        raise PrivacyError("Choose access, correction, erasure or grievance.")
    subject = _clean(subject, "Subject", 200)
    description = _clean(description, "Description", 4000)
    if source:
        if source not in SOURCE_DEPARTMENTS:
            raise PrivacyError("Unknown registry.")
        source_ref = _clean(source_ref, "Record reference", 64)
    else:
        source_ref = None
    if property_id and not re.fullmatch(r"P-\d{6}", property_id):
        raise PrivacyError("Property IDs look like P-000123.")
    open_count = session.scalar(select(func.count()).select_from(PrivacyRequest).where(
        PrivacyRequest.requester_id == user.id, PrivacyRequest.status.in_(OPEN_REQUEST))) or 0
    if open_count >= 10:
        raise PrivacyError("You already have 10 open requests. Wait for one to close before adding another.", 429)
    req = PrivacyRequest(kind=kind, requester_id=user.id, organisation_id=user.organisation_id, subject=subject,
                         description=description, source=source or None, source_ref=source_ref,
                         property_public_id=property_id or None,
                         due_at=_now() + timedelta(days=policy.request_response_days))
    session.add(req)
    session.flush()
    req.ref = f"PR-{req.id:06d}"
    note = "Request received."
    if source:
        note += (f" It concerns an official {source} record. We cannot change official records; if the record "
                 f"is wrong, the correction has to be made by {SOURCE_DEPARTMENTS[source]}.")
    _event(session, req, user, "created", note, to_status="submitted")
    audit.record(session, action="privacy_request_created", user=user, purpose="privacy", query=req.ref,
                 outcome=f"{kind}: {subject[:200]}", request=request, details={"ref": req.ref, "kind": kind})
    return req


def get_request(session: Session, user: User, ref: str) -> PrivacyRequest:
    """The request if this user may see it. Anyone else gets the same 'not found' as a missing one."""
    req = session.scalar(select(PrivacyRequest).where(PrivacyRequest.ref == (ref or "").upper()))
    if req is None or not (is_admin(user) or req.requester_id == user.id):
        raise PrivacyError("No such request.", 404)
    return req


def request_json(session: Session, req: PrivacyRequest, viewer: User) -> dict:
    admin = is_admin(viewer)
    users = {u.id: u for u in session.scalars(select(User).where(User.id.in_(
        [x for x in (req.requester_id, req.assigned_to) if x])))}
    q = select(PrivacyRequestEvent).where(PrivacyRequestEvent.request_id == req.id).order_by(PrivacyRequestEvent.id)
    if not admin:
        q = q.where(PrivacyRequestEvent.visible_to_requester)
    docs = session.execute(select(UploadedDocument.id, UploadedDocument.filename, UploadedDocument.size,
                                  UploadedDocument.content_type, UploadedDocument.uploaded_at)
                           .where(UploadedDocument.request_id == req.id).order_by(UploadedDocument.id)).all()
    requester = users.get(req.requester_id)
    out = {"ref": req.ref, "kind": req.kind, "status": req.status, "subject": req.subject,
           "description": req.description, "source": req.source, "source_ref": req.source_ref,
           "property_id": req.property_public_id, "created_at": req.created_at.isoformat(),
           "updated_at": req.updated_at.isoformat(), "due_at": req.due_at.isoformat(),
           "closed_at": req.closed_at.isoformat() if req.closed_at else None,
           "overdue": req.status in OPEN_REQUEST and req.due_at < _now(),
           "resolution": req.resolution, "outcome_code": req.outcome_code,
           "referral": SOURCE_DEPARTMENTS.get(req.source) if req.source else None,
           "documents": [{"id": d.id, "filename": d.filename, "size": d.size, "type": d.content_type,
                          "uploaded_at": d.uploaded_at.isoformat()} for d in docs],
           "events": [{"at": e.at.isoformat(), "kind": e.kind, "by_role": e.actor_role, "from": e.from_status,
                       "to": e.to_status, "note": e.note, "internal": not e.visible_to_requester}
                      for e in session.scalars(q)]}
    if admin:
        org = session.get(Organisation, req.organisation_id) if req.organisation_id else None
        out.update({"requester": {"name": requester.display_name if requester else "", "email":
                                  requester.email if requester else "", "role": requester.role if requester else "",
                                  "organisation": org.name if org else None,
                                  "erased": bool(requester and requester.erased_at)},
                    "assigned_to": users[req.assigned_to].display_name if req.assigned_to in users else None,
                    "allowed_outcomes": list(OUTCOMES[req.kind]), "allowed_transitions":
                        list(TRANSITIONS[req.status]),
                    "legal_hold": bool(requester and _user_held(session, requester.id))})
    return out


def requester_comment(session, user, req, note, request=None):
    if req.requester_id != user.id:
        raise PrivacyError("Only the requester can reply here.", 403)
    if req.status in CLOSED:
        raise PrivacyError("This request is closed. Open a new one if you need to.", 409)
    note = _clean(note, "Message", 4000)
    if req.status == "awaiting_requester":
        _event(session, req, user, "reply", note, "awaiting_requester", "in_progress")
        req.status = "in_progress"
    else:
        _event(session, req, user, "reply", note)
    req.updated_at = _now()
    audit.record(session, action="privacy_request_reply", user=user, purpose="privacy", query=req.ref,
                 outcome="requester replied", request=request)


def withdraw(session, user, req, request=None):
    if req.requester_id != user.id:
        raise PrivacyError("Only the requester can withdraw a request.", 403)
    if req.status in CLOSED:
        raise PrivacyError("This request is already closed.", 409)
    _event(session, req, user, "withdrawn", "Withdrawn by the requester.", req.status, "withdrawn")
    req.status, req.closed_at, req.updated_at = "withdrawn", _now(), _now()
    audit.record(session, action="privacy_request_withdrawn", user=user, purpose="privacy", query=req.ref,
                 request=request)


def add_document(session, user, req, filename: str, content_b64: str, request=None) -> UploadedDocument:
    if not (req.requester_id == user.id or is_admin(user)):
        raise PrivacyError("No such request.", 404)
    if req.status in CLOSED:
        raise PrivacyError("This request is closed.", 409)
    n = session.scalar(select(func.count()).select_from(UploadedDocument)
                       .where(UploadedDocument.request_id == req.id)) or 0
    if n >= MAX_DOCS_PER_REQUEST:
        raise PrivacyError(f"A request can have at most {MAX_DOCS_PER_REQUEST} documents.", 409)
    try:
        data = base64.b64decode(content_b64 or "", validate=True)
    except (binascii.Error, ValueError):
        raise PrivacyError("The file could not be read.") from None
    if not data:
        raise PrivacyError("The file is empty.")
    if len(data) > MAX_DOC_BYTES:
        raise PrivacyError("Files must be 5 MB or smaller.", 413)
    ctype = next((t for magic, t in DOC_TYPES.items() if data.startswith(magic)), None)
    if ctype is None:   # decided by content, never by the name or a client-sent type
        raise PrivacyError("Only PDF, PNG and JPEG files are accepted.", 415)
    if ctype == "application/pdf" and PDF_ACTIVE.search(data):
        raise PrivacyError("PDFs with scripts, embedded files or forms aren't accepted. Print to PDF and try again.",
                           415)
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", (filename or "document").strip())[:100] or "document"
    from . import docstore
    doc = UploadedDocument(request_id=req.id, uploaded_by=user.id, filename=name, content_type=ctype,
                           size=len(data), sha256=hashlib.sha256(data).hexdigest(), **docstore.put(data, ctype))
    session.add(doc)
    session.flush()
    _event(session, req, user, "document_added", f"Added {name} ({len(data):,} bytes).")
    req.updated_at = _now()
    audit.record(session, action="privacy_document_added", user=user, purpose="privacy", query=req.ref,
                 outcome=f"document {doc.id}, {ctype}, {len(data)} bytes", request=request)
    return doc


def get_document(session, user, req, doc_id: int, request=None) -> UploadedDocument:
    doc = session.get(UploadedDocument, doc_id)
    if doc is None or doc.request_id != req.id:
        raise PrivacyError("No such document.", 404)
    audit.record(session, action="privacy_document_downloaded", user=user, purpose="privacy", query=req.ref,
                 outcome=f"document {doc.id}", request=request)
    return doc


def admin_transition(session, admin, req, to_status: str, note: str, outcome_code: str = "", request=None):
    if to_status not in TRANSITIONS.get(req.status, ()):
        raise PrivacyError(f"A {req.status.replace('_', ' ')} request can't move to {to_status.replace('_', ' ')}.",
                           409)
    note = _clean(note, "Note", 4000, required=to_status in ("resolved", "rejected", "awaiting_requester"))
    if to_status in ("resolved", "rejected"):
        if outcome_code not in OUTCOMES[req.kind]:
            raise PrivacyError(f"Choose an outcome: {', '.join(OUTCOMES[req.kind])}.")
        if outcome_code == "account_erased" and req.outcome_code != "account_erased":
            raise PrivacyError("Use the erase action; it records this outcome itself.", 409)
        if outcome_code == "corrected_account" and req.outcome_code != "corrected_account":
            raise PrivacyError("Use the correct-name action; it records this outcome itself.", 409)
        req.resolution, req.outcome_code, req.closed_at = note, outcome_code, _now()
    else:
        req.closed_at = None
    _event(session, req, admin, "status", note, req.status, to_status)
    audit.record(session, action="privacy_request_status", user=admin, purpose="privacy_admin", query=req.ref,
                 outcome=f"{req.status} -> {to_status}" + (f" ({outcome_code})" if outcome_code else ""),
                 request=request)
    req.status, req.updated_at = to_status, _now()
    if req.assigned_to is None:
        req.assigned_to = admin.id


def admin_note(session, admin, req, note: str, internal: bool, request=None):
    note = _clean(note, "Note", 4000)
    _event(session, req, admin, "note", note, visible=not internal)
    req.updated_at = _now()
    if req.assigned_to is None:
        req.assigned_to = admin.id
    audit.record(session, action="privacy_request_note", user=admin, purpose="privacy_admin", query=req.ref,
                 outcome="internal note" if internal else "note to requester", request=request)


def _user_held(session, user_id) -> bool:
    return session.scalar(select(LegalHold.id).where(LegalHold.user_id == user_id,
                                                     LegalHold.released_at.is_(None)).limit(1)) is not None


def correct_name(session, admin, req, display_name: str, note: str, request=None):
    if req.kind != "correction" or req.status in CLOSED:
        raise PrivacyError("Only an open correction request can correct an account name.", 409)
    name = _clean(display_name, "Name", 120)
    note = _clean(note, "Note", 4000)
    user = session.get(User, req.requester_id)
    old = user.display_name
    user.display_name = name
    _event(session, req, admin, "account_corrected", f"Account name corrected. {note}", req.status, "resolved")
    req.status, req.outcome_code, req.resolution, req.closed_at, req.updated_at = (
        "resolved", "corrected_account", note, _now(), _now())
    audit.record(session, action="privacy_account_corrected", user=admin, purpose="privacy_admin", query=req.ref,
                 outcome=f"display name changed ({len(old)} -> {len(name)} characters)", request=request)


def erase_account(session, admin, req, note: str, request=None) -> dict:
    """
    Erase the requester's account: deactivate, pseudonymise, end sessions, and redact the personal
    content of their searches, report views and sign-ins. Audit entries (who/when/purpose/action)
    and the request itself stay. Refused for administrators and while a legal hold is active.
    """
    if req.kind != "erasure" or req.status in CLOSED:
        raise PrivacyError("Only an open erasure request can erase an account.", 409)
    note = _clean(note, "Note", 4000)
    user = session.get(User, req.requester_id)
    if user.erased_at:
        raise PrivacyError("This account is already erased.", 409)
    if user.role == "admin":
        raise PrivacyError("Administrator accounts can't be erased this way. Remove their admin role first.", 409)
    if _user_held(session, user.id) or session.scalar(select(LegalHold.id).where(
            LegalHold.category == "account_data", LegalHold.released_at.is_(None)).limit(1)):
        _event(session, req, admin, "erasure_blocked", "Erasure refused: a legal hold applies.", visible=False)
        audit.record(session, action="privacy_erasure_blocked", user=admin, purpose="privacy_admin", query=req.ref,
                     outcome="legal hold active", request=request)
        raise PrivacyError("A legal hold applies to this account, so it can't be erased now.", 409)
    actions = [a for k in ("search_history", "report_access", "auth_events") for a in CATEGORIES[k].audit_actions]
    session.execute(text("SELECT set_config('pc.redaction', :v, true)"), {"v": f"erasure:{req.id}"})
    redacted = session.execute(
        update(AuditEntry).where(AuditEntry.user_id == user.id, AuditEntry.action.in_(actions),
                                 AuditEntry.redacted_at.is_(None))
        .values(query=REDACTED, outcome=REDACTED, client_ip="", redacted_at=_now(),
                details=AuditEntry.details.op("-")(text("ARRAY['reference', 'query']")))
        .execution_options(synchronize_session=False)).rowcount
    session.execute(text("SELECT set_config('pc.redaction', '', true)"))
    session.execute(delete(UserSession).where(UserSession.user_id == user.id))
    user.email = f"erased-{user.id.hex[:12]}@erased.invalid"
    user.display_name = "Erased user"
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    user.is_active, user.erased_at = False, _now()
    _event(session, req, admin, "account_erased",
           f"Account erased; personal content of {redacted} activity records removed. Official registry records "
           f"are not affected. {note}", req.status, "resolved")
    req.status, req.outcome_code, req.resolution, req.closed_at, req.updated_at = (
        "resolved", "account_erased", note, _now(), _now())
    audit.record(session, action="privacy_account_erased", user=admin, purpose="privacy_admin", query=req.ref,
                 outcome=f"account deactivated and pseudonymised; {redacted} activity records redacted",
                 request=request)
    return {"redacted": redacted}


def list_requests(session, status: str | None = None, mine: User | None = None) -> list[dict]:
    q = select(PrivacyRequest, User.display_name).join(User, User.id == PrivacyRequest.requester_id)
    if mine is not None:
        q = q.where(PrivacyRequest.requester_id == mine.id)
    if status == "open":
        q = q.where(PrivacyRequest.status.in_(OPEN_REQUEST))
    elif status:
        q = q.where(PrivacyRequest.status == status)
    now = _now()
    return [{"ref": r.ref, "kind": r.kind, "status": r.status, "subject": r.subject,
             "created_at": r.created_at.isoformat(), "due_at": r.due_at.isoformat(),
             "overdue": r.status in OPEN_REQUEST and r.due_at < now,
             **({} if mine is not None else {"requester": name})}
            for r, name in session.execute(q.order_by(PrivacyRequest.id.desc()).limit(500))]


# ---------------------------------------------------------------- the requester's own data
def my_data(session: Session, user: User, request=None) -> dict:
    org = session.get(Organisation, user.organisation_id) if user.organisation_id else None
    acts = session.scalars(select(AuditEntry).where(AuditEntry.user_id == user.id).order_by(AuditEntry.id.desc())
                           .limit(1000)).all()
    by_kind = defaultdict(list)
    for a in acts:
        kind = next((k for k in ("search_history", "report_access", "auth_events")
                     if a.action in CATEGORIES[k].audit_actions), "other")
        by_kind[kind].append({"time": a.at.isoformat(), "action": a.action, "purpose": a.purpose,
                              "query": a.query, "outcome": a.outcome,
                              "reference": (a.details or {}).get("reference"), "redacted": bool(a.redacted_at)})
    out = {"account": {"name": user.display_name, "email": user.email, "role": user.role,
                       "organisation": org.name if org else None, "created_at": user.created_at.isoformat(),
                       "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None},
           "notice_acknowledgements": [{"version": n.notice_version, "at": n.at.isoformat()} for n in session.scalars(
               select(NoticeAcknowledgement).where(NoticeAcknowledgement.user_id == user.id)
               .order_by(NoticeAcknowledgement.id))],
           "searches": by_kind["search_history"][:300], "report_views": by_kind["report_access"][:300],
           "sign_ins": by_kind["auth_events"][:100], "privacy_requests": list_requests(session, mine=user),
           "note": "This is the data Property Check holds about you as a user. Registry records about property "
                   "you own are held by the source departments; we show them but cannot change them."}
    audit.record(session, action="privacy_my_data_viewed", user=user, purpose="privacy", request=request)
    return out


# ---------------------------------------------------------------- incidents
def create_incident(session, admin, *, title, description, severity, detected_at: datetime | None,
                    categories: list[str], affected_estimate: int | None, request=None) -> PrivacyIncident:
    title = _clean(title, "Title", 200)
    description = _clean(description, "Description", 8000)
    if severity not in INCIDENT_SEVERITIES:
        raise PrivacyError("Severity must be low, medium, high or critical.")
    bad = [c for c in categories if c not in CATEGORIES]
    if bad:
        raise PrivacyError(f"Unknown data categories: {', '.join(bad)}.")
    detected_at = detected_at or _now()
    if detected_at.tzinfo is None:
        raise PrivacyError("Give the detection time with a time zone.")
    if detected_at > _now() + timedelta(minutes=5):
        raise PrivacyError("Detection time can't be in the future.")
    if affected_estimate is not None and not 0 <= affected_estimate <= 10**9:
        raise PrivacyError("Affected estimate must be a positive number.")
    inc = PrivacyIncident(title=title, description=description, severity=severity, categories=categories,
                          affected_estimate=affected_estimate, detected_at=detected_at, reported_by=admin.id)
    session.add(inc)
    session.flush()
    inc.ref = f"PI-{inc.id:06d}"
    session.add(PrivacyIncidentEvent(incident_id=inc.id, actor_id=admin.id, kind="created", to_status="open",
                                     note=f"Recorded with severity {severity}."))
    audit.record(session, action="privacy_incident_created", user=admin, purpose="privacy_admin", query=inc.ref,
                 outcome=f"{severity}: {title}", request=request)
    return inc


def update_incident(session, admin, inc, *, note: str, status: str | None = None, board_notified: bool = False,
                    principals_notified: bool = False, request=None):
    note = _clean(note, "Note", 4000)
    if inc.status == "closed":
        raise PrivacyError("This incident is closed.", 409)
    changes = []
    if status and status != inc.status:
        if status not in INCIDENT_STATUSES:
            raise PrivacyError("Unknown incident status.")
        if INCIDENT_STATUSES.index(status) < INCIDENT_STATUSES.index(inc.status):
            raise PrivacyError("Incidents move forward only; add a note instead.", 409)
        session.add(PrivacyIncidentEvent(incident_id=inc.id, actor_id=admin.id, kind="status",
                                         from_status=inc.status, to_status=status, note=note))
        changes.append(f"{inc.status} -> {status}")
        inc.status = status
        if status == "closed":
            inc.closed_at = _now()
    for flag, attr, label in ((board_notified, "board_notified_at", "Data Protection Board notified"),
                              (principals_notified, "principals_notified_at", "affected people notified")):
        if flag and getattr(inc, attr) is None:
            setattr(inc, attr, _now())
            session.add(PrivacyIncidentEvent(incident_id=inc.id, actor_id=admin.id, kind=attr.replace("_at", ""),
                                             note=f"{label}. {note}"))
            changes.append(label)
    if not changes:
        session.add(PrivacyIncidentEvent(incident_id=inc.id, actor_id=admin.id, kind="note", note=note))
        changes.append("note")
    inc.updated_at = _now()
    audit.record(session, action="privacy_incident_updated", user=admin, purpose="privacy_admin", query=inc.ref,
                 outcome="; ".join(changes), request=request)


def incident_json(session, inc: PrivacyIncident, policy: Policy) -> dict:
    deadline = inc.detected_at + timedelta(hours=policy.incident_report_hours)
    return {"ref": inc.ref, "title": inc.title, "description": inc.description, "severity": inc.severity,
            "status": inc.status, "categories": inc.categories, "affected_estimate": inc.affected_estimate,
            "detected_at": inc.detected_at.isoformat(), "report_deadline": deadline.isoformat(),
            "report_overdue": inc.board_notified_at is None and inc.status != "closed" and deadline < _now(),
            "board_notified_at": inc.board_notified_at.isoformat() if inc.board_notified_at else None,
            "principals_notified_at": inc.principals_notified_at.isoformat() if inc.principals_notified_at else None,
            "events": [{"at": e.at.isoformat(), "kind": e.kind, "from": e.from_status, "to": e.to_status,
                        "note": e.note} for e in session.scalars(
                select(PrivacyIncidentEvent).where(PrivacyIncidentEvent.incident_id == inc.id)
                .order_by(PrivacyIncidentEvent.id))]}


# ---------------------------------------------------------------- legal holds
def place_hold(session, admin, *, reason: str, user_email: str | None = None, category: str | None = None,
               request=None) -> LegalHold:
    reason = _clean(reason, "Reason", 2000)
    if bool(user_email) == bool(category):
        raise PrivacyError("Hold either one user or one data category.")
    target = None
    if user_email:
        target = session.scalar(select(User).where(User.email == user_email.strip().lower()))
        if target is None:
            raise PrivacyError("No user with that email.", 404)
    elif category not in CATEGORIES:
        raise PrivacyError("Unknown data category.")
    hold = LegalHold(user_id=target.id if target else None, category=category or None, reason=reason,
                     placed_by=admin.id)
    session.add(hold)
    session.flush()
    audit.record(session, action="legal_hold_placed", user=admin, purpose="privacy_admin",
                 query=f"hold {hold.id}: " + (f"user {target.email}" if target else f"category {category}"),
                 outcome=reason[:500], request=request)
    return hold


def release_hold(session, admin, hold_id: int, note: str, request=None):
    note = _clean(note, "Note", 2000)
    hold = session.get(LegalHold, hold_id)
    if hold is None or hold.released_at:
        raise PrivacyError("No such active hold.", 404)
    hold.released_at, hold.released_by, hold.release_note = _now(), admin.id, note
    audit.record(session, action="legal_hold_released", user=admin, purpose="privacy_admin",
                 query=f"hold {hold.id}", outcome=note[:500], request=request)


def holds_json(session) -> list[dict]:
    users = {u.id: u for u in session.scalars(select(User))}
    return [{"id": h.id, "user": users[h.user_id].email if h.user_id in users else None, "category": h.category,
             "category_label": CATEGORIES[h.category].label if h.category in CATEGORIES else None,
             "reason": h.reason, "placed_at": h.placed_at.isoformat(),
             "placed_by": users[h.placed_by].display_name if h.placed_by in users else "",
             "released_at": h.released_at.isoformat() if h.released_at else None, "release_note": h.release_note}
            for h in session.scalars(select(LegalHold).order_by(LegalHold.id.desc()).limit(200))]


# ---------------------------------------------------------------- access review
SEARCH_ACTIONS = ("search", "search_denied", "view_report", "report_denied")


def access_review(session: Session, policy: Policy, days: int) -> dict:
    since = _now() - timedelta(days=days)
    rows = session.execute(select(AuditEntry.user_id, AuditEntry.action, AuditEntry.purpose, AuditEntry.details,
                                  AuditEntry.query)
                           .where(AuditEntry.at >= since, AuditEntry.action.in_(SEARCH_ACTIONS))).all()
    stats = defaultdict(lambda: {"searches": 0, "name_searches": 0, "report_views": 0, "denied": 0,
                                 "purposes": Counter(), "properties": set(), "denial_codes": Counter()})
    for uid, action, purpose, details, query in rows:
        s = stats[uid]
        if action == "search":
            s["searches"] += 1
            s["name_searches"] += (details or {}).get("input_type") == "name"
        elif action == "view_report":
            s["report_views"] += 1
            s["properties"].add(query)
        else:
            s["denied"] += 1
            s["denial_codes"][(details or {}).get("code", "")] += 1
        if action in ("search", "view_report"):
            s["purposes"][purpose] += 1
    users = {u.id: u for u in session.scalars(select(User).where(User.id.in_([k for k in stats if k])))}
    orgs = {o.id: o for o in session.scalars(select(Organisation))}
    limit = policy.name_search_daily_limit
    out = []
    for uid, s in stats.items():
        u = users.get(uid)
        flags = []
        if s["denied"] >= 5:
            flags.append(f"{s['denied']} refused attempts")
        if limit and s["name_searches"] >= limit * max(1, days) * 0.5:
            flags.append("heavy name searching")
        if s["report_views"] > 50 * days:
            flags.append("unusually many report views")
        if u and u.role == "admin" and (s["searches"] or s["report_views"]):
            flags.append("administrator searched personal data")
        if u and not u.is_active:
            flags.append("account inactive or erased")
        out.append({"user": u.display_name if u else "(unknown)", "email": u.email if u else "",
                    "role": u.role if u else "", "organisation": orgs[u.organisation_id].name
                    if u and u.organisation_id in orgs else None,
                    "searches": s["searches"], "name_searches": s["name_searches"],
                    "report_views": s["report_views"], "distinct_properties": len(s["properties"]),
                    "denied": s["denied"], "denial_codes": dict(s["denial_codes"]),
                    "purposes": dict(s["purposes"]), "flags": flags})
    out.sort(key=lambda r: (-len(r["flags"]), -(r["searches"] + r["report_views"])))
    by_org = Counter()
    for r in out:
        by_org[r["organisation"] or "(no organisation)"] += r["searches"] + r["report_views"]
    last = session.scalar(select(AccessReview).order_by(AccessReview.id.desc()).limit(1))
    return {"days": days, "since": since.isoformat(), "users": out, "by_organisation": dict(by_org),
            "flagged": sum(1 for r in out if r["flags"]),
            "last_review": {"at": last.at.isoformat(), "note": last.note} if last else None}


def sign_off_review(session, admin, policy, days: int, note: str, request=None) -> AccessReview:
    note = _clean(note, "Note", 4000)
    data = access_review(session, policy, days)
    row = AccessReview(reviewer_id=admin.id, period_start=datetime.fromisoformat(data["since"]), period_end=_now(),
                       note=note, findings={"users_reviewed": len(data["users"]), "flagged": data["flagged"],
                                            "flags": {r["email"]: r["flags"] for r in data["users"] if r["flags"]}})
    session.add(row)
    session.flush()
    audit.record(session, action="access_review_signed_off", user=admin, purpose="privacy_admin",
                 query=f"last {days} days", outcome=f"{len(data['users'])} users, {data['flagged']} flagged | {note}",
                 request=request)
    return row


# ---------------------------------------------------------------- inventory
def inventory(session: Session, policy: Policy) -> list[dict]:
    def count(model, *where):
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0
    audit_counts = dict(session.execute(select(AuditEntry.action, func.count()).group_by(AuditEntry.action)).all())
    redacted = dict(session.execute(select(AuditEntry.action, func.count()).where(AuditEntry.redacted_at.is_not(None))
                                    .group_by(AuditEntry.action)).all())
    all_audit = {a for c in CATEGORIES.values() for a in c.audit_actions}
    counts = {
        "account_data": count(User),
        "admin_audit": sum(n for a, n in audit_counts.items() if a not in all_audit),
        "source_records": count(SourceRecord),
        "derived_matching": count(Property) + count(RecordLink),
        "review_decisions": count(ReviewDecision),
        "privacy_requests": count(PrivacyRequest),
        "uploaded_documents": count(UploadedDocument),
        "privacy_incidents": count(PrivacyIncident),
    }
    out = []
    for key, c in CATEGORIES.items():
        n = counts.get(key, sum(audit_counts.get(a, 0) for a in c.audit_actions))
        rule = policy.retention.get(key)
        out.append({"key": key, "label": c.label, "classification": c.classification,
                    "classification_label": CLASSIFICATIONS[c.classification], "store": c.store, "description": c.description,
                    "records": n, "redacted": sum(redacted.get(a, 0) for a in c.audit_actions),
                    "retention": {"days": rule.days, "action": rule.action} if rule else None,
                    "allowed_actions": list(c.allowed_actions), "legal_note": c.legal_note})
    return out


def open_case_counts(session) -> dict:
    now = _now()
    return {
        "requests_open": session.scalar(select(func.count()).select_from(PrivacyRequest)
                                        .where(PrivacyRequest.status.in_(OPEN_REQUEST))) or 0,
        "requests_overdue": session.scalar(select(func.count()).select_from(PrivacyRequest).where(
            PrivacyRequest.status.in_(OPEN_REQUEST), PrivacyRequest.due_at < now)) or 0,
        "incidents_open": session.scalar(select(func.count()).select_from(PrivacyIncident)
                                         .where(PrivacyIncident.status.in_(OPEN_INCIDENT))) or 0,
        "holds_active": session.scalar(select(func.count()).select_from(LegalHold)
                                       .where(LegalHold.released_at.is_(None))) or 0,
    }
