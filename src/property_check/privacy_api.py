"""HTTP routes for the privacy notice, privacy requests and the administrators' privacy dashboard."""
from datetime import datetime
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, auth, governance, privacy, retention
from .auth import Principal, current_principal, require_csrf, require_mfa_session, require_roles
from .config import get_settings
from .db import get_db
from .schemas import StrictModel
from .models import (ORG_KINDS, GovernancePolicy, NoticeAcknowledgement, Organisation, PrivacyIncident,
                     RetentionRun, User)


def admin_write(p: Principal = Depends(require_csrf)) -> Principal:
    if p.user.role != "admin":
        raise HTTPException(403, "Only an administrator can do this.")
    return p


def admin_privilege_write(p: Principal = Depends(require_mfa_session)) -> Principal:
    """Changes to who can access what (organisation links, suspensions) need a two-factor session."""
    if p.user.role != "admin":
        raise HTTPException(403, "Only an administrator can do this.")
    return p


class AckIn(StrictModel):
    version: str = Field(min_length=1, max_length=40)


class RequestIn(StrictModel):
    kind: Literal["access", "correction", "erasure", "grievance"]
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    source: Literal["DORIS", "DLRC", "CERSAI", "MCA21"] | None = None
    source_ref: str | None = Field(default=None, max_length=64)
    property_id: str | None = Field(default=None, max_length=16)


class TextIn(StrictModel):
    note: str = Field(min_length=1, max_length=4000)


class DocIn(StrictModel):
    filename: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=7_200_000)   # 5 MB once decoded


class StatusIn(StrictModel):
    status: Literal["in_progress", "awaiting_requester", "resolved", "rejected"]
    note: str = Field(default="", max_length=4000)
    outcome_code: str = Field(default="", max_length=32)


class NoteIn(StrictModel):
    note: str = Field(min_length=1, max_length=4000)
    internal: bool = False


class NameIn(StrictModel):
    display_name: str = Field(min_length=1, max_length=120)
    note: str = Field(min_length=1, max_length=4000)


class PolicyIn(StrictModel):
    policy: dict
    note: str = Field(min_length=1, max_length=1000)


class RetentionIn(StrictModel):
    note: str = Field(min_length=1, max_length=1000)
    confirm: bool = False


class HoldIn(StrictModel):
    reason: str = Field(min_length=1, max_length=2000)
    user_email: str | None = Field(default=None, max_length=254)
    category: str | None = Field(default=None, max_length=32)


class IncidentIn(StrictModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=8000)
    severity: Literal["low", "medium", "high", "critical"]
    detected_at: datetime | None = None
    categories: list[str] = Field(default_factory=list, max_length=20)
    affected_estimate: int | None = None


class IncidentUpdateIn(StrictModel):
    note: str = Field(min_length=1, max_length=4000)
    status: Literal["open", "investigating", "contained", "resolved", "closed"] | None = None
    board_notified: bool = False
    principals_notified: bool = False


class ReviewIn(StrictModel):
    days: int = Field(30, ge=1, le=365)
    note: str = Field(min_length=1, max_length=4000)


class OrgIn(StrictModel):
    name: str = Field(min_length=2, max_length=160)
    kind: Literal["bank", "government", "law_firm", "platform", "other"]


class OrgActiveIn(StrictModel):
    active: bool
    note: str = Field(min_length=1, max_length=500)


class UserOrgIn(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    organisation_id: int | None = None
    note: str = Field(min_length=1, max_length=500)


def _err(e: privacy.PrivacyError):
    raise HTTPException(e.status, e.message)


def register(app: FastAPI) -> None:
    # ---------------------------------------------------------------- every signed-in user
    @app.get("/api/privacy/notice")
    def notice(p: Principal = Depends(current_principal), db: Session = Depends(get_db)):
        policy, row = governance.active(db)
        db.commit()
        return {"version": policy.notice_version, "text": policy.notice_text,
                "required": governance.needs_notice(db, policy, p.user), "policy_version": row.version,
                "grievance_contact": policy.grievance_contact, "response_days": policy.request_response_days,
                "retention": [{"label": governance.CATEGORIES[k].label, "days": r.days, "action": r.action,
                               "action_label": governance.RETENTION_ACTIONS[r.action]}
                              for k, r in policy.retention.items()]}

    @app.post("/api/privacy/notice/acknowledge")
    def acknowledge(body: AckIn, request: Request, p: Principal = Depends(require_csrf),
                    db: Session = Depends(get_db)):
        policy, row = governance.active(db)
        if body.version != policy.notice_version:
            raise HTTPException(409, "The privacy notice has changed. Reload and read the current version.")
        if governance.needs_notice(db, policy, p.user):
            db.add(NoticeAcknowledgement(user_id=p.user.id, notice_version=policy.notice_version,
                                         policy_version=row.version))
            audit.record(db, action="notice_acknowledged", user=p.user, purpose="privacy",
                         query=policy.notice_version, request=request)
        db.commit()
        return {"ok": True}

    @app.get("/api/privacy/my-data")
    def my_data(request: Request, p: Principal = Depends(current_principal), db: Session = Depends(get_db)):
        out = privacy.my_data(db, p.user, request=request)
        db.commit()
        return out

    @app.get("/api/privacy/requests")
    def my_requests(p: Principal = Depends(current_principal), db: Session = Depends(get_db)):
        return {"items": privacy.list_requests(db, mine=p.user)}

    @app.post("/api/privacy/requests", status_code=201)
    def create_request(body: RequestIn, request: Request, p: Principal = Depends(require_csrf),
                       db: Session = Depends(get_db)):
        policy, _ = governance.active(db)
        try:
            req = privacy.create_request(db, policy, p.user, kind=body.kind, subject=body.subject,
                                         description=body.description, source=body.source,
                                         source_ref=body.source_ref, property_id=body.property_id, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.request_json(db, req, p.user)

    @app.get("/api/privacy/requests/{ref}")
    def get_request(ref: str, request: Request, p: Principal = Depends(current_principal),
                    db: Session = Depends(get_db)):
        try:
            req = privacy.get_request(db, p.user, ref)
        except privacy.PrivacyError as e:
            _err(e)
        if p.user.id != req.requester_id:   # an administrator reading someone's request is audited
            audit.record(db, action="privacy_request_viewed", user=p.user, purpose="privacy_admin", query=req.ref,
                         request=request)
            db.commit()
        return privacy.request_json(db, req, p.user)

    @app.post("/api/privacy/requests/{ref}/reply")
    def reply(ref: str, body: TextIn, request: Request, p: Principal = Depends(require_csrf),
              db: Session = Depends(get_db)):
        try:
            req = privacy.get_request(db, p.user, ref)
            privacy.requester_comment(db, p.user, req, body.note, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.request_json(db, req, p.user)

    @app.post("/api/privacy/requests/{ref}/withdraw")
    def withdraw(ref: str, request: Request, p: Principal = Depends(require_csrf), db: Session = Depends(get_db)):
        try:
            req = privacy.get_request(db, p.user, ref)
            privacy.withdraw(db, p.user, req, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.request_json(db, req, p.user)

    @app.post("/api/privacy/requests/{ref}/documents", status_code=201,
              max_body_size=get_settings().max_upload_body_bytes)
    def upload(ref: str, body: DocIn, request: Request, p: Principal = Depends(require_csrf),
               db: Session = Depends(get_db)):
        try:
            req = privacy.get_request(db, p.user, ref)
            doc = privacy.add_document(db, p.user, req, body.filename, body.content_base64, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return {"id": doc.id, "filename": doc.filename, "size": doc.size, "type": doc.content_type}

    @app.get("/api/privacy/requests/{ref}/documents/{doc_id}")
    def download(ref: str, doc_id: int, request: Request, p: Principal = Depends(current_principal),
                 db: Session = Depends(get_db)):
        try:
            req = privacy.get_request(db, p.user, ref)
            doc = privacy.get_document(db, p.user, req, doc_id, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        from . import docstore
        return Response(docstore.get(doc), media_type=doc.content_type, headers={
            "Content-Disposition": f'attachment; filename="{doc.filename}"', "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'"})

    # ---------------------------------------------------------------- administrators
    @app.get("/api/admin/privacy/overview")
    def overview(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        policy, row = governance.active(db)
        db.commit()
        last = db.scalar(select(RetentionRun).order_by(RetentionRun.id.desc()).limit(1))
        return {"policy": {"version": row.version, "hash": row.policy_hash, "activated_at": row.activated_at.isoformat(),
                           "activated_by": row.activated_by, "note": row.note,
                           "file_differs": _file_hash() != row.policy_hash},
                "inventory": privacy.inventory(db, policy), "classifications": governance.CLASSIFICATIONS,
                "retention_actions": governance.RETENTION_ACTIONS, "cases": privacy.open_case_counts(db),
                "last_retention_run": _run_json(last) if last else None,
                "activities": list(policy.activities),
                "archive_key_configured": retention.archive_key() is not None}

    @app.get("/api/admin/privacy/policy")
    def policy_versions(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        policy, row = governance.active(db)
        db.commit()
        return {"active": {"version": row.version, "hash": row.policy_hash, "policy": row.policy},
                "versions": [{"version": v.version, "hash": v.policy_hash, "note": v.note, "by": v.activated_by,
                              "at": v.activated_at.isoformat(), "active": v.is_active}
                             for v in db.scalars(select(GovernancePolicy).order_by(GovernancePolicy.version.desc()))],
                "roles": list(governance.ROLES), "org_kinds": list(ORG_KINDS),
                "categories": {k: {"label": c.label, "allowed_actions": list(c.allowed_actions),
                                   "legal_note": c.legal_note} for k, c in governance.CATEGORIES.items()},
                "min_redact_days": governance.MIN_REDACT_DAYS}

    @app.post("/api/admin/privacy/policy")
    def activate_policy(body: PolicyIn, request: Request, p: Principal = Depends(admin_write),
                        db: Session = Depends(get_db)):
        try:
            proposed = governance.Policy.from_dict(body.policy)
            out = governance.activate(db, proposed, body.note, user=p.user, request=request)
        except governance.PolicyError as e:
            raise HTTPException(400, str(e)) from None
        db.commit()
        return out

    @app.post("/api/admin/privacy/retention/preview")
    def retention_preview(request: Request, p: Principal = Depends(admin_write), db: Session = Depends(get_db)):
        policy, row = governance.active(db)
        run = retention.run(db, policy, row.version, execute=False, actor=p.user.email, user=p.user, request=request)
        db.commit()
        return _run_json(run)

    @app.post("/api/admin/privacy/retention/run")
    def retention_run(body: RetentionIn, request: Request, p: Principal = Depends(admin_write),
                      db: Session = Depends(get_db)):
        if not body.confirm:
            raise HTTPException(400, "Confirm the run: it redacts or deletes records and can't be undone.")
        policy, row = governance.active(db)
        try:
            run = retention.run(db, policy, row.version, execute=True, note=body.note, actor=p.user.email,
                                user=p.user, request=request)
        except retention.RetentionError as e:
            db.rollback()
            raise HTTPException(409, str(e)) from None
        db.commit()
        return _run_json(run)

    @app.get("/api/admin/privacy/retention/runs")
    def retention_runs(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        return {"runs": [_run_json(r) for r in db.scalars(select(RetentionRun).order_by(RetentionRun.id.desc())
                                                          .limit(50))]}

    @app.get("/api/admin/privacy/holds")
    def holds(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        return {"holds": privacy.holds_json(db)}

    @app.post("/api/admin/privacy/holds", status_code=201)
    def place_hold(body: HoldIn, request: Request, p: Principal = Depends(admin_write), db: Session = Depends(get_db)):
        try:
            h = privacy.place_hold(db, p.user, reason=body.reason, user_email=body.user_email,
                                   category=body.category, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return {"id": h.id}

    @app.post("/api/admin/privacy/holds/{hold_id}/release")
    def release_hold(hold_id: int, body: TextIn, request: Request, p: Principal = Depends(admin_write),
                     db: Session = Depends(get_db)):
        try:
            privacy.release_hold(db, p.user, hold_id, body.note, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return {"ok": True}

    @app.get("/api/admin/privacy/requests")
    def all_requests(status: str = Query("", max_length=20), p: Principal = Depends(require_roles("admin")),
                     db: Session = Depends(get_db)):
        return {"items": privacy.list_requests(db, status or None)}

    def _admin_req(db, p, ref):
        try:
            return privacy.get_request(db, p.user, ref)
        except privacy.PrivacyError as e:
            _err(e)

    @app.post("/api/admin/privacy/requests/{ref}/status")
    def request_status(ref: str, body: StatusIn, request: Request, p: Principal = Depends(admin_write),
                       db: Session = Depends(get_db)):
        req = _admin_req(db, p, ref)
        try:
            privacy.admin_transition(db, p.user, req, body.status, body.note, body.outcome_code, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.request_json(db, req, p.user)

    @app.post("/api/admin/privacy/requests/{ref}/note")
    def request_note(ref: str, body: NoteIn, request: Request, p: Principal = Depends(admin_write),
                     db: Session = Depends(get_db)):
        req = _admin_req(db, p, ref)
        try:
            privacy.admin_note(db, p.user, req, body.note, body.internal, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.request_json(db, req, p.user)

    @app.post("/api/admin/privacy/requests/{ref}/erase")
    def erase(ref: str, body: TextIn, request: Request, p: Principal = Depends(admin_write),
              db: Session = Depends(get_db)):
        req = _admin_req(db, p, ref)
        try:
            out = privacy.erase_account(db, p.user, req, body.note, request=request)
        except privacy.PrivacyError as e:
            db.commit()   # keep the 'erasure blocked' audit entry and event
            _err(e)
        db.commit()
        return {**privacy.request_json(db, req, p.user), **out}

    @app.post("/api/admin/privacy/requests/{ref}/correct-name")
    def correct_name(ref: str, body: NameIn, request: Request, p: Principal = Depends(admin_write),
                     db: Session = Depends(get_db)):
        req = _admin_req(db, p, ref)
        try:
            privacy.correct_name(db, p.user, req, body.display_name, body.note, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.request_json(db, req, p.user)

    @app.get("/api/admin/privacy/incidents")
    def incidents(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        policy, _ = governance.active(db)
        return {"items": [privacy.incident_json(db, i, policy) for i in db.scalars(
            select(PrivacyIncident).order_by(PrivacyIncident.id.desc()).limit(200))],
            "report_hours": policy.incident_report_hours}

    @app.post("/api/admin/privacy/incidents", status_code=201)
    def create_incident(body: IncidentIn, request: Request, p: Principal = Depends(admin_write),
                        db: Session = Depends(get_db)):
        policy, _ = governance.active(db)
        try:
            inc = privacy.create_incident(db, p.user, title=body.title, description=body.description,
                                          severity=body.severity, detected_at=body.detected_at,
                                          categories=body.categories, affected_estimate=body.affected_estimate,
                                          request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.incident_json(db, inc, policy)

    @app.post("/api/admin/privacy/incidents/{ref}/update")
    def update_incident(ref: str, body: IncidentUpdateIn, request: Request, p: Principal = Depends(admin_write),
                        db: Session = Depends(get_db)):
        policy, _ = governance.active(db)
        inc = db.scalar(select(PrivacyIncident).where(PrivacyIncident.ref == ref.upper()))
        if inc is None:
            raise HTTPException(404, "No such incident.")
        try:
            privacy.update_incident(db, p.user, inc, note=body.note, status=body.status,
                                    board_notified=body.board_notified, principals_notified=body.principals_notified,
                                    request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return privacy.incident_json(db, inc, policy)

    @app.get("/api/admin/privacy/access-review")
    def access_review(request: Request, days: int = Query(30, ge=1, le=365),
                      p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        policy, _ = governance.active(db)
        out = privacy.access_review(db, policy, days)
        audit.record(db, action="access_review_viewed", user=p.user, purpose="privacy_admin",
                     query=f"last {days} days", outcome=f"{len(out['users'])} users", request=request)
        db.commit()
        return out

    @app.post("/api/admin/privacy/access-review", status_code=201)
    def sign_off(body: ReviewIn, request: Request, p: Principal = Depends(admin_write), db: Session = Depends(get_db)):
        policy, _ = governance.active(db)
        try:
            row = privacy.sign_off_review(db, p.user, policy, body.days, body.note, request=request)
        except privacy.PrivacyError as e:
            _err(e)
        db.commit()
        return {"id": row.id, "findings": row.findings}

    # ---------------------------------------------------------------- organisations
    @app.get("/api/admin/organisations")
    def organisations(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        users = db.execute(select(User.email, User.display_name, User.role, User.organisation_id, User.is_active)
                           .where(User.erased_at.is_(None)).order_by(User.email)).all()
        return {"organisations": [{"id": o.id, "name": o.name, "kind": o.kind, "active": o.is_active,
                                   "users": sum(1 for u in users if u.organisation_id == o.id)}
                                  for o in db.scalars(select(Organisation).order_by(Organisation.name))],
                "users": [{"email": u.email, "name": u.display_name, "role": u.role, "organisation_id":
                           u.organisation_id, "active": u.is_active} for u in users],
                "kinds": list(ORG_KINDS)}

    @app.post("/api/admin/organisations", status_code=201)
    def create_org(body: OrgIn, request: Request, p: Principal = Depends(admin_write), db: Session = Depends(get_db)):
        name = body.name.strip()
        if db.scalar(select(Organisation).where(Organisation.name == name)):
            raise HTTPException(409, "An organisation with that name exists.")
        org = Organisation(name=name, kind=body.kind)
        db.add(org)
        db.flush()
        audit.record(db, action="organisation_created", user=p.user, purpose="privacy_admin",
                     query=f"organisation {org.id}", outcome=f"{name} ({body.kind})", request=request)
        db.commit()
        return {"id": org.id}

    @app.post("/api/admin/organisations/{org_id}/active")
    def org_active(org_id: int, body: OrgActiveIn, request: Request, p: Principal = Depends(admin_privilege_write),
                   db: Session = Depends(get_db)):
        org = db.get(Organisation, org_id)
        if org is None:
            raise HTTPException(404, "No such organisation.")
        org.is_active = body.active
        audit.record(db, action="organisation_activated" if body.active else "organisation_suspended", user=p.user,
                     purpose="privacy_admin", query=f"organisation {org.id} ({org.name})", outcome=body.note,
                     request=request, details={"severity": "high", "privilege_change": True})
        if not body.active:   # a suspended organisation's users lose access now, not at their next sign-in
            for uid in db.scalars(select(User.id).where(User.organisation_id == org.id)).all():
                auth.revoke_all(db, uid)
        db.commit()
        return {"ok": True}

    @app.post("/api/admin/users/organisation")
    def user_org(body: UserOrgIn, request: Request, p: Principal = Depends(admin_privilege_write),
                 db: Session = Depends(get_db)):
        u = db.scalar(select(User).where(User.email == body.email.strip().lower()))
        if u is None or u.erased_at:
            raise HTTPException(404, "No such user.")
        org = db.get(Organisation, body.organisation_id) if body.organisation_id else None
        if body.organisation_id and org is None:
            raise HTTPException(404, "No such organisation.")
        if u.role == "official" and org is not None and org.kind != "government":
            raise HTTPException(400, "Officials can only belong to a government organisation.")
        if u.role == "bank" and org is not None and org.kind not in ("bank", "law_firm", "other"):
            raise HTTPException(400, "Bank users can't belong to a government organisation.")
        before = u.organisation_id
        u.organisation_id = org.id if org else None
        audit.record(db, action="user_organisation_changed", user=p.user, purpose="privacy_admin", query=u.email,
                     outcome=f"-> {org.name if org else '(none)'} | {body.note}", request=request,
                     details={"severity": "high", "privilege_change": True, "from": before,
                              "to": u.organisation_id})
        if before != u.organisation_id:   # access changes: end the user's sessions
            auth.revoke_all(db, u.id)
        db.commit()
        return {"ok": True}


def _file_hash() -> str | None:
    try:
        return governance.load_file().policy_hash
    except governance.PolicyError:
        return None


def _run_json(r: RetentionRun) -> dict:
    return {"id": r.id, "mode": r.mode, "status": r.status, "by": r.triggered_by, "note": r.note,
            "policy_version": r.policy_version, "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None, "results": r.results}
