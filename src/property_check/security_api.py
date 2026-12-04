"""HTTP routes: account security (two-factor, sessions, sign-in history), the administrators' security
dashboard and user administration, and SSO sign-in."""
import html
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import audit, auth, mfa, ratelimit, security, sso
from .auth import Principal, current_principal, require_csrf, require_mfa_session, require_roles
from .config import get_settings
from .db import get_db
from .models import ROLES, AuditEntry, Organisation, User, UserSession
from .schemas import StrictModel

SSO_COOKIE = "pc_sso"
LOGIN_HISTORY_ACTIONS = ("login", "login_sso", "login_failed", "logout", "mfa_failed", "mfa_recovery_used",
                         "account_locked", "session_suspicious", "session_revoked", "sessions_revoked_all",
                         "mfa_enrolled", "mfa_disabled", "mfa_reset", "recovery_codes_regenerated", "sso_failed")
DEFAULT_SEVERITY = {"login_failed": "info", "mfa_failed": "warning", "account_locked": "high",
                    "credential_stuffing": "high", "session_suspicious": "warning", "rate_limited": "warning",
                    "access_denied_burst": "warning", "admin_route_denied": "warning", "unusual_search": "warning",
                    "unusual_reports": "warning", "user_role_changed": "high", "user_active_changed": "high",
                    "user_organisation_changed": "high", "organisation_suspended": "high", "mfa_reset": "high",
                    "mfa_disabled": "warning", "sso_failed": "warning"}


class CodeIn(StrictModel):
    code: str = Field(min_length=6, max_length=24, pattern=r"^[A-Za-z0-9 -]+$")


class RevokeAllIn(StrictModel):
    include_current: bool = False


class NoteIn(StrictModel):
    note: str = Field(min_length=3, max_length=500)


class RoleIn(StrictModel):
    role: Literal["citizen", "bank", "official", "admin"]
    note: str = Field(min_length=3, max_length=500)


class ActiveIn(StrictModel):
    active: bool
    note: str = Field(min_length=3, max_length=500)


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def _sessions(db: Session, user_id, current_family=None) -> list[dict]:
    now = datetime.now(timezone.utc)
    rows = db.scalars(select(UserSession).where(UserSession.user_id == user_id, UserSession.replaced_at.is_(None),
                                                UserSession.expires_at > now)
                      .order_by(UserSession.started_at.desc())).all()
    return [{"id": str(r.family_id), "started_at": _iso(r.started_at), "last_seen_at": _iso(r.last_seen_at),
             "expires_at": _iso(r.expires_at), "ip": r.ip, "user_agent": r.user_agent, "method": r.auth_method,
             "mfa": r.mfa_verified_at is not None, "restricted": r.restricted, "suspicious": r.suspicious or [],
             "current": current_family is not None and r.family_id == current_family} for r in rows]


def _entry(a: AuditEntry, email: str | None = None) -> dict:
    d = a.details or {}
    return {"id": a.id, "time": a.at.isoformat(), "action": a.action, "user": email or "", "role": a.role,
            "ip": a.client_ip, "query": a.query, "outcome": a.outcome, "redacted": a.redacted_at is not None,
            "severity": d.get("severity") or DEFAULT_SEVERITY.get(a.action, "info"),
            "details": {k: v for k, v in d.items() if k != "severity"}}


def _user_or_404(db: Session, user_id: str) -> User:
    import uuid
    try:
        u = db.get(User, uuid.UUID(user_id))
    except ValueError:
        u = None
    if u is None or u.erased_at:
        raise HTTPException(404, "No such user.")
    return u


def _limit_writes(request: Request, p: Principal) -> None:
    ratelimit.enforce(request, [(f"write:user:{p.user.id}", get_settings().rl_write_per_user_minute, 60)],
                      user=p.user)


def register(app: FastAPI) -> None:
    settings = get_settings()

    # ---------------------------------------------------------------- my account security
    @app.get("/api/security/me")
    def my_security(p: Principal = Depends(current_principal), db: Session = Depends(get_db)):
        u = p.user
        history = db.scalars(select(AuditEntry).where(
            or_(AuditEntry.user_id == u.id, (AuditEntry.query == u.email) & (AuditEntry.action == "login_failed")),
            AuditEntry.action.in_(LOGIN_HISTORY_ACTIONS)).order_by(AuditEntry.id.desc()).limit(50)).all()
        return {"mfa": mfa.status(db, u), "sessions": _sessions(db, u.id, p.session.family_id),
                "history": [_entry(a) for a in history],
                "policy": {"session_hours": settings.session_hours_privileged if auth.privileged(u)
                           else settings.session_hours, "idle_minutes": settings.session_idle_minutes,
                           "mfa_required_roles": sorted(settings.mfa_roles)}}

    @app.post("/api/security/mfa/setup")
    def mfa_setup(request: Request, p: Principal = Depends(require_csrf), db: Session = Depends(get_db)):
        _limit_writes(request, p)
        try:
            out = mfa.begin_enrolment(db, p.user)
        except mfa.MFAError as e:
            raise HTTPException(e.status, e.message, headers={"X-Denial-Code": e.code})
        db.commit()
        return out

    @app.post("/api/security/mfa/confirm")
    def mfa_confirm(body: CodeIn, request: Request, response: Response, p: Principal = Depends(require_csrf),
                    db: Session = Depends(get_db)):
        ratelimit.enforce(request, [(f"mfa:user:{p.user.id}", settings.rl_mfa_per_user_15min, 900)], user=p.user)
        try:
            codes = mfa.confirm_enrolment(db, p.user, body.code)
        except mfa.MFAError as e:
            raise HTTPException(e.status, e.message, headers={"X-Denial-Code": e.code})
        security.event(db, "mfa_enrolled", user=p.user, request=request, outcome="two-factor turned on")
        # A privilege change: new session token and CSRF token, other sessions ended.
        auth.revoke_all(db, p.user.id, keep_family=p.session.family_id)
        token, sess = auth.elevate(db, p.session)
        db.commit()
        from .api import _set_session_cookie
        _set_session_cookie(response, token)
        return {"recovery_codes": codes, "csrf": sess.csrf_token,
                "message": "Two-factor authentication is on. Save these recovery codes somewhere safe: "
                           "each works once, and they won't be shown again."}

    @app.post("/api/security/mfa/disable")
    def mfa_disable(body: CodeIn, request: Request, p: Principal = Depends(require_csrf),
                    db: Session = Depends(get_db)):
        if mfa.required(p.user):
            raise HTTPException(403, "Your role must use two-factor authentication. An administrator can reset it "
                                     "if you've lost your device.")
        ratelimit.enforce(request, [(f"mfa:user:{p.user.id}", settings.rl_mfa_per_user_15min, 900)], user=p.user)
        try:
            mfa.verify(db, p.user, body.code)
        except mfa.MFAError as e:
            security.event_now("mfa_failed", user=p.user, request=request, severity="warning", outcome=e.code,
                               details={"context": "disable"})
            raise HTTPException(e.status, e.message, headers={"X-Denial-Code": e.code})
        mfa.disable(db, p.user)
        security.event(db, "mfa_disabled", user=p.user, request=request, severity="warning",
                       outcome="turned off by the user")
        db.commit()
        return {"ok": True}

    @app.post("/api/security/mfa/recovery-codes")
    def new_recovery_codes(body: CodeIn, request: Request, p: Principal = Depends(require_csrf),
                           db: Session = Depends(get_db)):
        ratelimit.enforce(request, [(f"mfa:user:{p.user.id}", settings.rl_mfa_per_user_15min, 900)], user=p.user)
        try:
            mfa.verify(db, p.user, body.code)
        except mfa.MFAError as e:
            security.event_now("mfa_failed", user=p.user, request=request, severity="warning", outcome=e.code,
                               details={"context": "recovery_codes"})
            raise HTTPException(e.status, e.message, headers={"X-Denial-Code": e.code})
        codes = mfa.issue_recovery_codes(db, p.user)
        security.event(db, "recovery_codes_regenerated", user=p.user, request=request,
                       outcome="old recovery codes no longer work")
        db.commit()
        return {"recovery_codes": codes}

    @app.post("/api/security/sessions/{family_id}/revoke")
    def revoke_mine(family_id: str, request: Request, response: Response, p: Principal = Depends(require_csrf),
                    db: Session = Depends(get_db)):
        import uuid
        try:
            fam = uuid.UUID(family_id)
        except ValueError:
            raise HTTPException(404, "No such session.") from None
        n = auth.revoke_family(db, p.user.id, fam)      # only the caller's own sessions match
        if not n:
            raise HTTPException(404, "No such session.")
        security.event(db, "session_revoked", user=p.user, request=request, outcome="by the user",
                       details={"session": family_id, "current": fam == p.session.family_id})
        db.commit()
        return {"ok": True, "signed_out": fam == p.session.family_id}

    @app.post("/api/security/sessions/revoke-all")
    def revoke_all_mine(request: Request, body: RevokeAllIn | None = None, p: Principal = Depends(require_csrf),
                        db: Session = Depends(get_db)):
        keep = None if (body and body.include_current) else p.session.family_id
        n = auth.revoke_all(db, p.user.id, keep_family=keep)
        security.event(db, "sessions_revoked_all", user=p.user, request=request,
                       outcome="including this one" if keep is None else "all others", details={"rows": n})
        db.commit()
        return {"ok": True, "signed_out": keep is None}

    # ---------------------------------------------------------------- administrators: monitoring
    @app.get("/api/admin/security/overview")
    def overview(request: Request, hours: int = Query(24, ge=1, le=24 * 30), severity: str = Query("", max_length=8),
                 action: str = Query("", max_length=32), p: Principal = Depends(require_roles("admin")),
                 db: Session = Depends(get_db)):
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        counts = dict(db.execute(select(AuditEntry.action, func.count()).where(
            AuditEntry.at >= since, AuditEntry.action.in_(security.SECURITY_ACTIONS + ("search_denied",
                                                                                     "report_denied")))
            .group_by(AuditEntry.action)).all())
        top_ips = db.execute(select(AuditEntry.client_ip, func.count(), func.count(func.distinct(AuditEntry.query)))
                             .where(AuditEntry.at >= since, AuditEntry.action == "login_failed",
                                    AuditEntry.client_ip != "")
                             .group_by(AuditEntry.client_ip).order_by(func.count().desc()).limit(10)).all()
        q = (select(AuditEntry, User.email).outerjoin(User, User.id == AuditEntry.user_id)
             .where(AuditEntry.at >= since, AuditEntry.action.in_(security.SECURITY_ACTIONS)))
        if action:
            q = q.where(AuditEntry.action == action)
        rows = db.execute(q.order_by(AuditEntry.id.desc()).limit(300)).all()
        events = [_entry(a, e) for a, e in rows]
        if severity in security.SEVERITIES:
            events = [e for e in events if e["severity"] == severity]
        now = datetime.now(timezone.utc)
        users = db.scalars(select(User).where(User.erased_at.is_(None))).all()
        mfa_on = {u.id for u in users if mfa.enabled(db, u)}
        missing = [{"id": str(u.id), "email": u.email, "role": u.role} for u in users
                   if u.is_active and u.role in settings.mfa_roles and u.id not in mfa_on]
        locked = [{"id": str(u.id), "email": u.email, "until": _iso(u.locked_until)} for u in users
                  if u.locked_until and u.locked_until > now]
        suspicious = db.execute(select(UserSession, User.email).join(User, User.id == UserSession.user_id)
                                .where(UserSession.replaced_at.is_(None), UserSession.expires_at > now,
                                       func.jsonb_array_length(UserSession.suspicious) > 0)).all()
        active = db.scalar(select(func.count(func.distinct(UserSession.family_id)))
                           .where(UserSession.expires_at > now, UserSession.replaced_at.is_(None))) or 0
        security.event(db, "security_viewed", user=p.user, request=request, query=f"last {hours}h",
                       outcome=f"{len(events)} events")
        db.commit()
        return {"hours": hours, "counts": counts,
                "summary": {"failed_logins": counts.get("login_failed", 0), "mfa_failures": counts.get("mfa_failed", 0),
                            "locked_accounts": len(locked), "rate_limited": counts.get("rate_limited", 0),
                            "denied": counts.get("search_denied", 0) + counts.get("report_denied", 0)
                            + counts.get("admin_route_denied", 0) + counts.get("access_denied_burst", 0),
                            "privilege_changes": sum(counts.get(a, 0) for a in security.PRIVILEGE_ACTIONS),
                            "alerts": sum(counts.get(a, 0) for a in ("credential_stuffing", "unusual_search",
                                                                     "unusual_reports", "session_suspicious",
                                                                     "access_denied_burst")),
                            "active_sessions": active, "users_without_required_mfa": len(missing)},
                "top_failed_ips": [{"ip": ip, "failures": n, "accounts": a} for ip, n, a in top_ips],
                "missing_mfa": missing, "locked": locked,
                "suspicious_sessions": [{"user": e, "id": str(s.family_id), "ip": s.ip, "reasons": s.suspicious,
                                         "started_at": _iso(s.started_at)} for s, e in suspicious],
                "events": events, "actions": list(security.SECURITY_ACTIONS),
                "config": {"mfa_required_roles": sorted(settings.mfa_roles),
                           "rate_limiting": settings.rate_limit_enabled, "environment": settings.environment,
                           "mfa_keys_configured": mfa.available(), "cookie_secure": settings.cookie_secure,
                           "sso": [x.public() for x in sso.usable(sso.load())]}}

    @app.get("/api/admin/security/sessions")
    def all_sessions(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        now = datetime.now(timezone.utc)
        rows = db.execute(select(UserSession, User.email, User.role).join(User, User.id == UserSession.user_id)
                          .where(UserSession.replaced_at.is_(None), UserSession.expires_at > now)
                          .order_by(UserSession.last_seen_at.desc()).limit(500)).all()
        return {"sessions": [{"id": str(s.family_id), "user_id": str(s.user_id), "user": e, "role": r,
                              "started_at": _iso(s.started_at), "last_seen_at": _iso(s.last_seen_at),
                              "ip": s.ip, "user_agent": s.user_agent, "method": s.auth_method,
                              "mfa": s.mfa_verified_at is not None, "restricted": s.restricted,
                              "suspicious": s.suspicious or [], "current": s.family_id == p.session.family_id}
                             for s, e, r in rows]}

    @app.post("/api/admin/security/sessions/{family_id}/revoke")
    def admin_revoke(family_id: str, body: NoteIn, request: Request, p: Principal = Depends(require_csrf),
                     db: Session = Depends(get_db)):
        _admin(p)
        import uuid
        try:
            fam = uuid.UUID(family_id)
        except ValueError:
            raise HTTPException(404, "No such session.") from None
        row = db.scalar(select(UserSession).where(UserSession.family_id == fam).limit(1))
        if row is None:
            raise HTTPException(404, "No such session.")
        target = db.get(User, row.user_id)
        auth.revoke_family(db, row.user_id, fam)
        security.event(db, "session_revoked", user=p.user, request=request, severity="warning", query=target.email,
                       outcome=f"by an administrator | {body.note}", details={"session": family_id})
        db.commit()
        return {"ok": True}

    # ---------------------------------------------------------------- administrators: users
    @app.get("/api/admin/users")
    def users(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        now = datetime.now(timezone.utc)
        orgs = {o.id: o.name for o in db.scalars(select(Organisation))}
        counts = dict(db.execute(select(UserSession.user_id, func.count(func.distinct(UserSession.family_id)))
                                 .where(UserSession.expires_at > now, UserSession.replaced_at.is_(None))
                                 .group_by(UserSession.user_id)).all())
        out = []
        for u in db.scalars(select(User).where(User.erased_at.is_(None)).order_by(User.email)):
            out.append({"id": str(u.id), "email": u.email, "name": u.display_name, "role": u.role,
                        "organisation": orgs.get(u.organisation_id), "active": u.is_active,
                        "mfa": mfa.enabled(db, u), "mfa_required": mfa.required(u),
                        "locked": bool(u.locked_until and u.locked_until > now),
                        "last_login_at": _iso(u.last_login_at), "sessions": counts.get(u.id, 0),
                        "self": u.id == p.user.id})
        return {"users": out, "roles": list(ROLES)}

    def _admin(p: Principal) -> None:
        if p.user.role != "admin":
            raise HTTPException(403, "Only an administrator can do this.")

    def _not_self(p: Principal, u: User) -> None:
        if u.id == p.user.id:
            raise HTTPException(409, "You can't change your own access. Ask another administrator.")

    @app.post("/api/admin/users/{user_id}/role")
    def set_role(user_id: str, body: RoleIn, request: Request, p: Principal = Depends(require_mfa_session),
                 db: Session = Depends(get_db)):
        _admin(p)
        u = _user_or_404(db, user_id)
        _not_self(p, u)
        org = db.get(Organisation, u.organisation_id) if u.organisation_id else None
        if body.role == "official" and (org is None or org.kind != "government"):
            raise HTTPException(400, "Officials must belong to a government organisation. Link the user first.")
        if body.role == "bank" and (org is None or org.kind == "government"):
            raise HTTPException(400, "Bank users must belong to a bank or other non-government organisation.")
        if u.role == body.role:
            return {"ok": True, "changed": False}
        before = u.role
        u.role = body.role
        n = auth.revoke_all(db, u.id)
        security.event(db, "user_role_changed", user=p.user, request=request, severity="high", query=u.email,
                       outcome=f"{before} -> {body.role} | {body.note}",
                       details={"from": before, "to": body.role, "sessions_ended": n, "privilege_change": True})
        db.commit()
        return {"ok": True, "changed": True}

    @app.post("/api/admin/users/{user_id}/active")
    def set_active(user_id: str, body: ActiveIn, request: Request, p: Principal = Depends(require_mfa_session),
                   db: Session = Depends(get_db)):
        _admin(p)
        u = _user_or_404(db, user_id)
        _not_self(p, u)
        u.is_active = body.active
        n = 0 if body.active else auth.revoke_all(db, u.id)
        security.event(db, "user_active_changed", user=p.user, request=request, severity="high", query=u.email,
                       outcome=f"{'activated' if body.active else 'deactivated'} | {body.note}",
                       details={"active": body.active, "sessions_ended": n, "privilege_change": True})
        db.commit()
        return {"ok": True}

    @app.post("/api/admin/users/{user_id}/mfa-reset")
    def reset_mfa(user_id: str, body: NoteIn, request: Request, p: Principal = Depends(require_mfa_session),
                  db: Session = Depends(get_db)):
        _admin(p)
        u = _user_or_404(db, user_id)
        _not_self(p, u)
        mfa.disable(db, u)
        n = auth.revoke_all(db, u.id)
        security.event(db, "mfa_reset", user=p.user, request=request, severity="high", query=u.email,
                       outcome=f"two-factor removed; the user must set it up again | {body.note}",
                       details={"sessions_ended": n, "privilege_change": True})
        db.commit()
        return {"ok": True}

    @app.post("/api/admin/users/{user_id}/revoke-sessions")
    def admin_revoke_user(user_id: str, body: NoteIn, request: Request, p: Principal = Depends(require_csrf),
                          db: Session = Depends(get_db)):
        _admin(p)
        u = _user_or_404(db, user_id)
        n = auth.revoke_all(db, u.id, keep_family=p.session.family_id if u.id == p.user.id else None)
        security.event(db, "sessions_revoked_all", user=p.user, request=request, severity="warning", query=u.email,
                       outcome=f"by an administrator | {body.note}", details={"rows": n})
        db.commit()
        return {"ok": True}

    @app.post("/api/admin/users/{user_id}/unlock")
    def unlock(user_id: str, body: NoteIn, request: Request, p: Principal = Depends(require_mfa_session),
               db: Session = Depends(get_db)):
        _admin(p)
        u = _user_or_404(db, user_id)
        u.locked_until, u.failed_logins = None, 0
        security.event(db, "user_unlocked", user=p.user, request=request, severity="warning", query=u.email,
                       outcome=body.note, details={"privilege_change": True})
        db.commit()
        return {"ok": True}

    # ---------------------------------------------------------------- SSO
    @app.get("/api/auth/sso/providers")
    def sso_providers():
        try:
            return {"providers": [p.public() for p in sso.usable(sso.load())]}
        except ValueError:
            return {"providers": []}

    def _redirect_uri(request: Request, pid: str) -> str:
        return str(request.url_for("sso_callback", provider_id=pid))

    @app.get("/api/auth/sso/{provider_id}/start")
    def sso_start(provider_id: str, request: Request, db: Session = Depends(get_db)):
        ip = audit.client_ip(request)
        ratelimit.enforce(request, [(f"login:ip:{ip}", settings.rl_login_per_ip_15min, 900)])
        try:
            provider = sso.get_provider(sso.load(), provider_id)
            state, url = sso.start(db, provider, _redirect_uri(request, provider.id), ip)
        except (sso.SSOError, ValueError) as e:
            security.event_now("sso_failed", request=request, severity="warning", query=provider_id[:40],
                               outcome=getattr(e, "reason", str(e))[:200])
            return _sso_page("/#login", getattr(e, "message", "Single sign-on isn't available."))
        except Exception:
            security.event_now("sso_failed", request=request, severity="warning", query=provider_id[:40],
                               outcome="identity provider unreachable")
            return _sso_page("/#login", "The sign-in service couldn't be reached. Try again later.")
        db.commit()
        r = RedirectResponse(url, status_code=302)
        # SameSite=Lax: the identity provider's redirect back is a cross-site top-level navigation.
        r.set_cookie(SSO_COOKIE, state, httponly=True, secure=settings.cookie_secure, samesite="lax",
                     max_age=sso.CHALLENGE_MINUTES * 60, path="/api/auth/sso")
        return r

    @app.get("/api/auth/sso/{provider_id}/callback", name="sso_callback")
    def sso_callback(provider_id: str, request: Request, code: str = Query("", max_length=2048),
                     state: str = Query("", max_length=256), db: Session = Depends(get_db)):
        import hmac
        cookie = request.cookies.get(SSO_COOKIE, "")
        try:
            if not state or not cookie or not hmac.compare_digest(state, cookie):
                raise sso.SSOError("state does not match this browser (possible login CSRF)")
            if not code:
                raise sso.SSOError("no authorisation code (the user may have cancelled)")
            provider = sso.get_provider(sso.load(), provider_id)
            user, claims = sso.finish(db, provider, state, code)
        except sso.SSOError as e:
            db.commit()   # the state is single-use even when the sign-in fails
            security.event_now("sso_failed", request=request, severity="warning", query=provider_id[:40],
                               outcome=e.reason[:200])
            return _sso_page("/#login", e.message, clear=True)
        except Exception:
            db.rollback()
            security.event_now("sso_failed", request=request, severity="warning", query=provider_id[:40],
                               outcome="unexpected error talking to the identity provider")
            return _sso_page("/#login", "Single sign-on didn't work. Try again or use your password.", clear=True)
        method = f"sso:{provider.id}"
        page = _sso_page("/", None, clear=True)
        if sso.idp_asserted_mfa(provider, claims):
            app.state.complete_login(db, request, page, user, mfa_verified=True, method=method,
                                     details={"mfa": "idp"})
        else:
            out = app.state.after_password(db, request, page, user, method=method)
            if out.get("mfa_required"):
                return _sso_page("/#mfa", None, clear=True, response=page)
        return page


def _sso_page(target: str, message: str | None, clear: bool = False, response: HTMLResponse | None = None):
    """Leave the SSO round trip with a same-site navigation, so the SameSite=Strict session cookie
    is sent on the next request. No script: a meta refresh works under the strict CSP."""
    delay = 4 if message else 0
    body = (f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="{delay};url={html.escape(target)}">'
            f'<title>Signing in</title><p>{html.escape(message or "Signing in…")} '
            f'<a href="{html.escape(target)}">Continue</a></p>')
    r = response or HTMLResponse(body)
    if response is not None:
        r.body = body.encode()
        r.headers["content-length"] = str(len(r.body))
    if clear:
        r.delete_cookie(SSO_COOKIE, path="/api/auth/sso")
    return r
