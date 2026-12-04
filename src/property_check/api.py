"""HTTP API and static UI."""
import csv
import logging
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import (audit, auth, governance, mfa, observability, ops, pipeline, privacy_api, ratelimit, secretstore,
               security, security_api, sync)
from .auth import Principal, current_principal, require_csrf, require_roles
from .schemas import StrictModel
from .config import get_settings
from .db import get_db
from .connectors import registry
from .models import (AuditEntry, LoginChallenge, Organisation, Property, RecordLink, ReviewDecision,
                     SourceRecord, User)
from .search import classify, search

log = logging.getLogger("property_check")
WEB = Path(__file__).parent / "web"
# Probes and metrics answer over plain http inside the container network (the proxy terminates TLS).
PROBE_PATHS = ("/healthz", "/readyz", "/metrics")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/styles.css": ("styles.css", "text/css; charset=utf-8"),
          "/privacy.js": ("privacy.js", "text/javascript; charset=utf-8"),
          "/security.js": ("security.js", "text/javascript; charset=utf-8")}
ROLES = {"citizen": "Citizen / buyer", "bank": "Bank / lender", "official": "Government official", "admin": "Administrator"}
# Search purposes come from the privacy policy in force (governance.py). These label the other
# purposes that appear in the audit log.
OTHER_AUDIT_PURPOSES = {"review": "Resolving the review queue", "auth": "Signing in or out",
                        "sources": "Managing data sources", "administration": "Platform administration",
                        "privacy": "Privacy request or notice", "privacy_admin": "Privacy administration",
                        "audit": "Reviewing the audit log", "security": "Security event"}
PUBLIC_ID = re.compile(r"P-\d{6}")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Permitted-Cross-Domain-Policies": "none",
}
HSTS = "max-age=31536000; includeSubDomains"
MFA_COOKIE = "pc_mfa"


class LoginIn(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class CodeIn(StrictModel):
    code: str = Field(min_length=6, max_length=24, pattern=r"^[A-Za-z0-9 -]+$")


class SyncIn(StrictModel):
    force: bool = False   # ignore the stored cursor and re-read everything


class DecisionIn(StrictModel):
    source: Literal["CERSAI", "MCA21"]
    ref: str = Field(pattern=r"^\d{5,15}$")
    decision: Literal["confirm", "reject", "reopen"]
    property_id: str | None = Field(default=None, pattern=r"^P-\d{6}$")
    note: str = Field(default="", max_length=300)


def _government_official(db: Session, user: User) -> bool:
    org = governance.organisation(db, user)
    return user.role == "official" and org is not None and org.is_active and org.kind == "government"


def _me(p: Principal, db: Session) -> dict:
    u = p.user
    policy, row = governance.active(db)
    org = governance.organisation(db, u)
    official = _government_official(db, u)
    return {"user": {"name": u.display_name, "email": u.email, "role": u.role, "role_label": ROLES[u.role],
                     "organisation": {"name": org.name, "kind": org.kind, "active": org.is_active} if org else None},
            "csrf": p.session.csrf_token,
            "session": {"id": str(p.session.family_id), "restricted": auth._restriction(u, p.session),
                        "mfa_verified": p.session.mfa_verified_at is not None},
            "mfa": mfa.status(db, u),
            "notice": {"version": policy.notice_version,
                       "required": governance.needs_notice(db, policy, u)},
            "can": {"review": official or u.role == "admin", "decide": official,
                    "audit": u.role == "admin", "sources": u.role == "admin", "privacy_admin": u.role == "admin",
                    "security_admin": u.role == "admin"}}


def _deny(db: Session, request: Request, user: User, action: str, purpose: str, query: str,
          e: governance.PurposeDenied, policy_version: int, input_type: str | None = None):
    """Refused searches and report views are audited too: they feed the access review."""
    audit.record(db, action=action, user=user, purpose=purpose[:32], query=query, outcome=e.message,
                 request=request, details={"code": e.code, "policy_version": policy_version,
                                           **({"input_type": input_type} if input_type else {})})
    db.commit()
    raise HTTPException(e.status, e.message, headers={"X-Denial-Code": e.code})


def create_app() -> FastAPI:
    settings = get_settings()
    # Request bodies over the limit get 413, with or without Content-Length (FastAPI/Starlette's limiter).
    # Document uploads have their own, larger limit on that route.
    app = FastAPI(title="Property Check", docs_url=None, redoc_url=None, openapi_url=None, debug=False,
                  max_body_size=settings.max_body_bytes)
    observability.ensure_info(settings)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if settings.require_https and request.url.scheme != "https" and path not in PROBE_PATHS:
            # Behind the TLS proxy the scheme comes from X-Forwarded-Proto (trusted proxies only).
            if request.method in ("GET", "HEAD"):
                response = RedirectResponse(str(request.url.replace(scheme="https")), status_code=308)
            else:
                response = JSONResponse({"detail": "HTTPS is required."}, status_code=403)
        elif len(request.url.query.encode()) > settings.max_query_bytes:
            response = JSONResponse({"detail": "The request address is too long."}, status_code=414)
        elif path.startswith("/api/") and settings.rate_limit_enabled and settings.rl_api_per_ip_minute > 0:
            ip = audit.client_ip(request)
            try:
                await run_in_threadpool(ratelimit.enforce, request,
                                        [(f"api:ip:{ip}", settings.rl_api_per_ip_minute, 60)])
                response = await call_next(request)
            except HTTPException as e:
                response = JSONResponse({"detail": e.detail}, status_code=e.status_code, headers=e.headers)
        else:
            response = await call_next(request)
        if path.startswith("/api/") and response.status_code in (401, 403) and path != "/api/me":
            await run_in_threadpool(security.after_denied, request, response.status_code)
        new_token = getattr(request.state, "new_session_token", None)
        if new_token:
            _set_session_cookie(response, new_token)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if settings.cookie_secure:
            response.headers.setdefault("Strict-Transport-Security", HSTS)
        return response

    @app.middleware("http")
    async def observe(request: Request, call_next):
        # Outermost: request id, latency and the request log (route template, never the raw path).
        rid = observability.new_request_id(request.headers.get("x-request-id"))
        token = observability.request_id.set(rid)
        observability.HTTP_IN_FLIGHT.inc()
        t0 = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            elapsed = time.perf_counter() - t0
            observability.HTTP_IN_FLIGHT.dec()
            route = observability.route_template(request)
            if route not in PROBE_PATHS:
                observability.HTTP_REQUESTS.labels(request.method, route, str(status)).inc()
                observability.HTTP_LATENCY.labels(request.method, route).observe(elapsed)
                observability.log_request(request.method, route, status, elapsed)
            observability.request_id.reset(token)

    if settings.cors_list:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_list, allow_credentials=True,
                           allow_methods=["GET", "POST"], allow_headers=["Content-Type", auth.CSRF_HEADER])

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        # Say which fields are wrong, but never echo the submitted values (they can be passwords).
        errors = [{"loc": [str(x) for x in e.get("loc", [])][-3:], "msg": str(e.get("msg", ""))[:200],
                   "type": e.get("type", "")} for e in exc.errors()[:20]]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):  # never leak a stack trace to the client
        log.exception("Unhandled error on %s", observability.route_template(request))
        observability.ERRORS.labels("http").inc()
        try:   # shared across processes, for the server-error alert
            await run_in_threadpool(ratelimit.bump, "ops:errors5xx", 10**9, 300)
        except Exception:
            pass
        return JSONResponse({"detail": "Something went wrong on the server."}, status_code=500)

    for path, (name, ctype) in STATIC.items():
        app.add_api_route(path, (lambda n=name, c=ctype: FileResponse(WEB / n, media_type=c)), methods=["GET", "HEAD"],
                          include_in_schema=False)

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    def healthz():
        """Liveness: the process is up and serving. No database call, so a database outage doesn't make
        the orchestrator restart every app container."""
        return {"status": "ok"}

    @app.api_route("/readyz", methods=["GET", "HEAD"], include_in_schema=False)
    def readyz():
        """Readiness: database reachable, migrations applied, required keys present. 503 otherwise.
        Only check names and ok/fail; no error details."""
        ready, checks = ops.readiness()
        return JSONResponse({"status": "ready" if ready else "not_ready", "release": settings.release,
                             "checks": checks}, status_code=200 if ready else 503)

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request):
        if not settings.metrics_enabled:
            raise HTTPException(404)
        token = secretstore.get("PC_METRICS_TOKEN")
        if token:
            given = request.headers.get("authorization", "")
            if not secrets.compare_digest(given.encode(), f"Bearer {token}".encode()):
                raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})
        elif settings.strict:   # staging/production never serve metrics without a token
            raise HTTPException(404)
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
        return PlainTextResponse(generate_latest(observability.REGISTRY), media_type=CONTENT_TYPE_LATEST)

    # ---------------------------------------------------------------- auth
    @app.post("/api/auth/login")
    def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
        email = body.email.strip().lower()[:254]
        ip = audit.client_ip(request)
        ratelimit.enforce(request, [(f"login:ip:{ip}", settings.rl_login_per_ip_15min, 900),
                                    (f"login:acct:{email}", settings.rl_login_per_account_15min, 900)])
        try:
            user = auth.authenticate(db, email, body.password)
        except auth.LoginError as e:
            audit.record(db, action="login_failed", user=e.user, purpose="auth", query=email,
                         outcome=e.message, request=request)
            security.after_login_failure(db, request, email, e.user, e.locked_now)
            db.commit()
            raise HTTPException(e.status_code, e.message)
        return _after_password(db, request, response, user, method="password")

    @app.post("/api/auth/mfa")
    def login_mfa(body: CodeIn, request: Request, response: Response, db: Session = Depends(get_db)):
        """Second step of sign-in: the code from the authenticator app, or a recovery code."""
        token = request.cookies.get(MFA_COOKIE, "")
        ch = db.get(LoginChallenge, auth.sha(token)) if token else None
        now = auth._now()
        if ch is None or ch.kind != "mfa" or ch.expires_at < now:
            raise HTTPException(401, "Your sign-in expired. Enter your email and password again.")
        user = db.get(User, ch.user_id)
        if user is None or not user.is_active:
            raise HTTPException(401, "Your sign-in expired. Enter your email and password again.")
        ratelimit.enforce(request, [(f"mfa:user:{user.id}", settings.rl_mfa_per_user_15min, 900)], user=user)
        if auth.is_locked(user):
            db.delete(ch)
            db.commit()
            raise HTTPException(429, "Too many failed attempts. Try again later.")
        try:
            method = mfa.verify(db, user, body.code)
        except mfa.MFAError as e:
            ch.attempts += 1
            locked = auth.register_failure(db, user)
            security.event(db, "mfa_failed", user=user, request=request,
                           severity="high" if locked else "warning", outcome=e.code,
                           details={"attempt": ch.attempts, "locked": locked})
            if locked:
                security.event(db, "account_locked", user=user, request=request, severity="high",
                               query=user.email, outcome="locked after repeated wrong two-factor codes")
            if ch.attempts >= settings.mfa_max_attempts or locked:
                db.delete(ch)
                response_detail = "Too many wrong codes. Sign in again."
            else:
                response_detail = e.message
            db.commit()
            raise HTTPException(e.status, response_detail,
                                headers={"X-Denial-Code": e.code})
        db.delete(ch)
        if method == "recovery":
            left = mfa.recovery_codes_left(db, user)
            security.event(db, "mfa_recovery_used", user=user, request=request, severity="warning",
                           outcome=f"{left} recovery code(s) left", details={"left": left})
        out = _complete_login(db, request, response, user, mfa_verified=True, method="password",
                              details={"mfa": method})
        response.delete_cookie(MFA_COOKIE, path="/api/auth")
        return out

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response, p: Principal = Depends(require_csrf),
               db: Session = Depends(get_db)):
        audit.record(db, action="logout", user=p.user, purpose="auth", request=request)
        db.commit()
        auth.revoke_family(db, p.user.id, p.session.family_id)
        db.commit()
        response.delete_cookie(auth.cookie_name(), path="/", secure=settings.cookie_secure, httponly=True,
                               samesite="strict")
        return {"ok": True}

    @app.get("/api/me")
    def me(p: Principal = Depends(current_principal), db: Session = Depends(get_db)):
        out = _me(p, db)
        db.commit()   # the first request on a fresh database activates the policy file
        return out

    # ---------------------------------------------------------------- search and reports
    @app.get("/api/meta")
    def meta(p: Principal = Depends(current_principal), db: Session = Depends(get_db)):
        examples = []
        demo = Path(get_settings().data_dir) / "demo" / "demo_queries.csv"
        if demo.exists():
            with open(demo, newline="", encoding="utf-8") as f:
                examples = [{"query": r["search_input"], "type": r["input_type"]} for r in csv.DictReader(f)]
        pending = db.scalar(select(func.count()).select_from(RecordLink)
                            .where(RecordLink.status.in_(("review", "unmatched")))) or 0
        props = db.scalar(select(func.count()).select_from(Property).where(Property.is_current)) or 0
        policy, row = governance.active(db)
        allowed = governance.allowed_purposes(policy, p.user, governance.organisation(db, p.user))
        return {"roles": ROLES, "purposes": {x.key: x.label for x in allowed},
                "purpose_details": [x.public() for x in allowed], "policy_version": row.version,
                "name_search_allowed": p.user.role in policy.name_search_roles and any(x.name_search for x in allowed),
                "examples": examples,
                "stats": {"properties": props,
                          "pending_review": pending if _me(p, db)["can"]["review"] else None}}

    @app.get("/api/search")
    def do_search(request: Request, q: str = Query("", max_length=120), purpose: str = Query("", max_length=32),
                  ref: str = Query("", max_length=64), p: Principal = Depends(current_principal),
                  db: Session = Depends(get_db)):
        q = q.strip()
        ip = audit.client_ip(request)
        ratelimit.enforce(request, [(f"search:user:{p.user.id}", settings.rl_search_per_user_minute, 60),
                                    (f"searchday:user:{p.user.id}", settings.rl_search_per_user_day, 86400),
                                    (f"search:ip:{ip}", settings.rl_search_per_ip_minute, 60)], user=p.user)
        policy, row = governance.active(db)
        kind = classify(q) if q else None
        try:
            chosen = governance.check_access(db, policy, p.user, purpose, ref, input_type=kind or "none")
        except governance.PurposeDenied as e:
            _deny(db, request, p.user, "search_denied", purpose, q, e, row.version, kind)
        if not q:
            raise HTTPException(400, "Enter something to search for.")
        kind, hits = search(db, q)
        audit.record(db, action="search", user=p.user, purpose=chosen.key, query=q,
                     outcome=f"{len(hits)} result(s)", request=request,
                     details={"input_type": kind, "policy_version": row.version,
                              **({"reference": ref.strip()} if ref.strip() else {})})
        db.commit()
        security.after_search(request, p.user, "search")
        return {"query": q, "input_type": kind, "results": [h.summary for h in hits]}

    @app.get("/api/property/{public_id}")
    def report(public_id: str, request: Request, purpose: str = Query("", max_length=32),
               ref: str = Query("", max_length=64), p: Principal = Depends(current_principal),
               db: Session = Depends(get_db)):
        ratelimit.enforce(request, [(f"report:user:{p.user.id}", settings.rl_report_per_user_minute, 60)],
                          user=p.user)
        policy, row = governance.active(db)
        try:
            governance.check_access(db, policy, p.user, purpose, ref)
        except governance.PurposeDenied as e:
            _deny(db, request, p.user, "report_denied", purpose, public_id[:20], e, row.version)
        if not PUBLIC_ID.fullmatch(public_id):
            raise HTTPException(404, "No such property.")
        prop = db.scalar(select(Property).where(Property.public_id == public_id, Property.is_current))
        if prop is None:
            raise HTTPException(404, "No such property.")
        audit.record(db, action="view_report", user=p.user, purpose=purpose, query=public_id,
                     outcome=prop.display, request=request,
                     details={"policy_version": row.version, **({"reference": ref.strip()} if ref.strip() else {})})
        db.commit()
        security.after_search(request, p.user, "report")
        return {**prop.report, "freshness": sync.freshness(db)}

    # ---------------------------------------------------------------- review queue
    @app.get("/api/review")
    def review_queue(p: Principal = Depends(require_roles("official", "admin")), db: Session = Depends(get_db)):
        if p.user.role == "official" and not _government_official(db, p.user):
            raise HTTPException(403, "Only officials of an active government organisation can see the review queue.")
        links = db.scalars(select(RecordLink).where(RecordLink.status != "auto")).all()
        props = {r.id: r for r in db.scalars(select(Property))}
        by_pub = {r.public_id: r for r in props.values()}
        payloads = {(s, r): pl for s, r, pl in db.execute(
            select(SourceRecord.source, SourceRecord.source_ref, SourceRecord.payload)
            .where(SourceRecord.is_latest, SourceRecord.source.in_(("CERSAI", "MCA21", "DORIS"))))}
        latest = {}
        for d, name, role in db.execute(select(ReviewDecision, User.display_name, User.role)
                                        .join(User, User.id == ReviewDecision.user_id)
                                        .order_by(ReviewDecision.id)):
            latest[(d.source, d.source_ref)] = None if d.decision == "reopen" else {
                "time": d.created_at.isoformat(), "by": name, "role": role, "note": d.note, "decision": d.decision}
        ref = lambda row: {"pid": row.public_id, "address": row.display} if row else None
        order = {"review": 0, "unmatched": 1, "confirmed": 2, "rejected": 3}
        items = []
        for l in sorted(links, key=lambda l: (order.get(l.status, 4), l.source, l.source_ref)):
            prop = props.get(l.property_id)
            det = l.details or {}
            items.append({
                "source": l.source, "ref": l.source_ref, "status": l.status, "reason": l.reason,
                "confidence": l.confidence, "resolvable": bool(det.get("resolvable")),
                "pending": l.status in ("review", "unmatched"),
                "suggested": ref(prop) if l.status == "review" else None,
                "linked": ref(prop) if l.status == "confirmed" else None,
                "rejected_suggestion": ref(by_pub.get(det.get("rejected_pid"))),
                "candidates": [ref(by_pub.get(c)) for c in det.get("candidates") or [] if by_pub.get(c)],
                "original_reason": (det.get("original") or {}).get("reason"),
                "evidence": det.get("evidence"), "algorithm_version": l.algorithm_version,
                "config_id": l.config_id,
                "decision": latest.get((l.source, l.source_ref)),
                "record": payloads.get((l.source, l.source_ref), {})})
        return {"items": items}

    @app.post("/api/review/decision")
    def decide(body: DecisionIn, request: Request, p: Principal = Depends(require_csrf),
               db: Session = Depends(get_db)):
        if not _government_official(db, p.user):
            raise HTTPException(403, "Only a government official can resolve review items.")
        d = ReviewDecision(source=body.source, source_ref=body.ref, decision=body.decision,
                           property_public_id=body.property_id, note=body.note.strip(), user_id=p.user.id)
        db.add(d)
        db.flush()
        try:
            pipeline.recompute(db, strict_decision_id=d.id, cause="review_decision",
                               cause_keys={(body.source, body.ref)})
        except pipeline.DecisionError as e:
            db.rollback()
            raise HTTPException(409, str(e))
        except pipeline.MatchingVersionError as e:
            db.rollback()
            raise HTTPException(409, str(e))
        link = db.get(RecordLink, (body.source, body.ref))
        target = db.get(Property, link.property_id) if link and link.property_id else None
        outcome = {"confirm": f"linked to {target.public_id} ({target.display})" if target else "linked",
                   "reject": "rejected; not shown in any report",
                   "reopen": "decision undone; back in the queue"}[body.decision]
        audit.record(db, action=f"review_{body.decision}", user=p.user, purpose="review",
                     query=f"{body.source} {body.ref}",
                     outcome=outcome + (f" | note: {d.note}" if d.note else ""), request=request)
        db.commit()
        return {"ok": True, "message": f"{body.source} {body.ref}: {outcome}.",
                "pid": target.public_id if target else None}

    # ---------------------------------------------------------------- data sources (admin)
    def _known_source(source: str) -> str:
        try:
            return registry.get(source).source
        except KeyError:
            raise HTTPException(404, "No such source.") from None

    @app.get("/api/admin/sources")
    def sources_overview(p: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
        from . import processing
        return {**sync.overview(db), "processing": processing.overview(),
                "matching": pipeline.matching_overview(db)}

    @app.get("/api/admin/sources/{source}/runs/{run_id}/rejections")
    def run_rejections(source: str, run_id: int, p: Principal = Depends(require_roles("admin")),
                       db: Session = Depends(get_db)):
        from .models import SyncRejection, SyncRun
        run = db.get(SyncRun, run_id)
        if run is None or run.source != _known_source(source):
            raise HTTPException(404, "No such sync run.")
        rows = db.scalars(select(SyncRejection).where(SyncRejection.sync_run_id == run_id)
                          .order_by(SyncRejection.id).limit(500))
        return {"run_id": run_id, "rejected": run.rejected, "items": [
            {"row_number": r.row_number, "source_ref": r.source_ref, "reasons": r.reasons.get("reasons", [])}
            for r in rows]}

    @app.post("/api/admin/sources/{source}/sync", status_code=202)
    def queue_sync(source: str, request: Request, body: SyncIn | None = None, p: Principal = Depends(require_csrf),
                   db: Session = Depends(get_db)):
        if p.user.role != "admin":
            raise HTTPException(403, "Only an administrator can start a sync.")
        source = _known_source(source)
        try:
            run = sync.enqueue(db, source, trigger="admin", user_id=p.user.id, force=bool(body and body.force))
        except sync.AlreadyQueued as e:
            raise HTTPException(409, str(e))
        audit.record(db, action="sync_queued", user=p.user, purpose="sources", query=source,
                     outcome=f"run {run.id}" + (" (full re-read)" if run.force else ""), request=request)
        db.commit()
        return {"run_id": run.id, "status": run.status,
                "message": f"{source} sync queued. The background worker will pick it up shortly."}

    @app.post("/api/admin/sources/{source}/accept-schema")
    def accept_schema(source: str, request: Request, p: Principal = Depends(require_csrf),
                      db: Session = Depends(get_db)):
        if p.user.role != "admin":
            raise HTTPException(403, "Only an administrator can accept a schema change.")
        source = _known_source(source)
        try:
            st = sync.accept_schema(db, source)
        except ValueError as e:
            raise HTTPException(409, str(e))
        audit.record(db, action="schema_accepted", user=p.user, purpose="sources", query=source,
                     outcome="approved new fields: " + ", ".join(st.accepted_fields), request=request)
        db.commit()
        return {"ok": True, "message": f"{source}'s new field set is accepted. Run a sync to import it."}

    # ---------------------------------------------------------------- audit log
    @app.get("/api/audit")
    def audit_log(request: Request, limit: int = Query(200, ge=1, le=1000),
                  action: str = Query("", max_length=40), user: str = Query("", max_length=254),
                  purpose: str = Query("", max_length=32), p: Principal = Depends(require_roles("admin")),
                  db: Session = Depends(get_db)):
        q = (select(AuditEntry, User.display_name, User.email, Organisation.name)
             .outerjoin(User, User.id == AuditEntry.user_id)
             .outerjoin(Organisation, Organisation.id == AuditEntry.organisation_id))
        if action:
            q = q.where(AuditEntry.action == action)
        if purpose:
            q = q.where(AuditEntry.purpose == purpose)
        if user:
            q = q.where(User.email == user.strip().lower())
        rows = db.execute(q.order_by(AuditEntry.id.desc()).limit(limit)).all()
        filters = ", ".join(f"{k}={v}" for k, v in (("action", action), ("user", user), ("purpose", purpose)) if v)
        # Reading the audit log is itself audited.
        audit.record(db, action="audit_viewed", user=p.user, purpose="audit", query=filters or "(no filter)",
                     outcome=f"{len(rows)} entries", request=request)
        db.commit()
        policy, _ = governance.active(db)
        return {"roles": ROLES, "purposes": {**{k: x.label for k, x in policy.purposes.items()},
                                             **OTHER_AUDIT_PURPOSES}, "entries": [
            {"time": a.at.isoformat(), "user": name or "", "email": email or "", "organisation": org,
             "role": a.role, "purpose": a.purpose, "action": a.action, "query": a.query, "outcome": a.outcome,
             "ip": a.client_ip, "details": a.details, "redacted": a.redacted_at is not None}
            for a, name, email, org in rows]}

    # ---------------------------------------------------------------- sign-in helpers
    def _after_password(db: Session, request: Request, response: Response, user: User, method: str,
                        details: dict | None = None) -> dict:
        """Password (or SSO) accepted: ask for the two-factor code, or require set-up, or sign in."""
        if mfa.enabled(db, user):
            token = secrets.token_urlsafe(32)
            db.execute(delete(LoginChallenge).where(LoginChallenge.user_id == user.id,
                                                    LoginChallenge.kind == "mfa"))
            db.add(LoginChallenge(token_hash=auth.sha(token), kind="mfa", user_id=user.id,
                                  expires_at=auth._now() + timedelta(minutes=settings.mfa_challenge_minutes),
                                  data={"method": method}))
            db.commit()
            response.set_cookie(MFA_COOKIE, token, httponly=True, secure=settings.cookie_secure, samesite="strict",
                                max_age=settings.mfa_challenge_minutes * 60, path="/api/auth")
            return {"mfa_required": True}
        restricted = "mfa_enrolment" if mfa.required(user) else None
        return _complete_login(db, request, response, user, mfa_verified=False, method=method,
                               restricted=restricted, details=details)

    def _complete_login(db: Session, request: Request, response: Response, user: User, *, mfa_verified: bool,
                        method: str, restricted: str | None = None, details: dict | None = None) -> dict:
        token, sess = auth.start_session(db, user, request, mfa_verified=mfa_verified, restricted=restricted,
                                         method=method)
        new_ip = _new_ip(db, user, sess.ip)
        if new_ip:
            sess.suspicious = ["new_ip"]
        audit.record(db, action="login_sso" if method.startswith("sso:") else "login", user=user, purpose="auth",
                     request=request, details={"method": method, "mfa": (details or {}).get("mfa", "none"),
                                               **({"new_ip": True} if new_ip else {}),
                                               **({"restricted": restricted} if restricted else {})})
        db.commit()
        _set_session_cookie(response, token)
        return _me(Principal(user, sess), db)

    def _new_ip(db: Session, user: User, ip: str) -> bool:
        """True if the user has signed in before, but never from this IP (last 50 sign-ins)."""
        if not ip:
            return False
        recent = db.scalars(select(AuditEntry.client_ip).where(
            AuditEntry.user_id == user.id, AuditEntry.action.in_(("login", "login_sso")))
            .order_by(AuditEntry.id.desc()).limit(50)).all()
        return bool(recent) and ip not in recent

    app.state.after_password = _after_password
    app.state.complete_login = _complete_login
    privacy_api.register(app)
    security_api.register(app)
    return app


def _set_session_cookie(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(auth.cookie_name(), token, httponly=True, secure=s.cookie_secure, samesite="strict",
                        max_age=max(s.session_hours, s.session_hours_privileged) * 3600, path="/")

