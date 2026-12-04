"""
Security events and detectors.

Security events are audit_log entries with purpose "security" and details.severity
(info | warning | high). They are append-only like everything else in the audit log.

- Personal authentication events (failed codes, rate-limit hits, alerts about a user's activity)
  are in the auth_events retention category and can be redacted after the retention period.
- Administrative security actions (role changes, two-factor resets, session revocations) are
  never redacted.

event()      adds an entry to the caller's transaction (atomic with the change it describes).
event_now()  writes in its own transaction, for refusals and alerts raised on a failing request.

Detectors run inline and record an alert at most once per window per subject:
repeated failed sign-ins, credential stuffing from one IP, unusual search or report volume,
bursts of refused requests, and non-administrators probing admin routes.
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import audit
from . import db as dbm
from . import ratelimit
from .config import get_settings
from .models import AuditEntry, User

log = logging.getLogger("property_check.security")

# Personal authentication events: retention may redact these (governance auth_events, migration 0006).
AUTH_EVENT_ACTIONS = ("login", "login_failed", "logout", "mfa_failed", "mfa_recovery_used", "login_sso",
                      "sso_failed", "session_suspicious", "rate_limited", "access_denied_burst",
                      "credential_stuffing", "unusual_search", "unusual_reports", "account_locked",
                      "admin_route_denied")
# Administrative security actions: kept for accountability, never redacted.
ADMIN_SECURITY_ACTIONS = ("mfa_enrolled", "mfa_disabled", "mfa_reset", "recovery_codes_regenerated",
                          "session_revoked", "sessions_revoked_all", "user_role_changed", "user_active_changed",
                          "user_unlocked", "user_organisation_changed", "organisation_activated",
                          "organisation_suspended", "security_viewed", "mfa_keys_rotated")
SECURITY_ACTIONS = AUTH_EVENT_ACTIONS + ADMIN_SECURITY_ACTIONS
PRIVILEGE_ACTIONS = ("user_role_changed", "user_active_changed", "user_organisation_changed",
                     "organisation_activated", "organisation_suspended", "mfa_reset", "mfa_disabled",
                     "user_unlocked")
SEVERITIES = ("info", "warning", "high")


def event(db: Session, action: str, *, user: User | None = None, request: Request | None = None,
          severity: str = "info", query: str = "", outcome: str = "", details: dict | None = None) -> None:
    audit.record(db, action=action, user=user, purpose="security", query=query, outcome=outcome,
                 request=request, details={"severity": severity, **(details or {})})
    if severity == "high":
        log.warning("security event %s (%s)", action, outcome[:120])


def event_now(action: str, **kw) -> None:
    try:
        with dbm.session() as s:
            user = kw.pop("user", None)
            if user is not None:
                user = s.get(User, user.id)
            event(s, action, user=user, **kw)
            s.commit()
    except Exception:   # monitoring must never break the request it observes
        log.exception("could not record security event %s", action)


# ---------------------------------------------------------------------------- detectors
def after_login_failure(db: Session, request: Request, email: str, user: User | None, locked_now: bool) -> None:
    s = get_settings()
    ip = audit.client_ip(request)
    if locked_now and user is not None:
        event(db, "account_locked", user=user, request=request, severity="high", query=email,
              outcome=f"locked for {s.lockout_minutes} minutes after {s.max_failed_logins} failed sign-ins")
    since = datetime.now(timezone.utc) - timedelta(minutes=15)
    accounts = db.scalar(select(func.count(func.distinct(AuditEntry.query))).where(
        AuditEntry.action == "login_failed", AuditEntry.client_ip == ip, AuditEntry.at >= since)) or 0
    if ip and accounts >= s.mon_stuffing_accounts_per_ip and ratelimit.first_in_window(f"stuffing:{ip}", 3600):
        event(db, "credential_stuffing", request=request, severity="high", query=ip,
              outcome=f"failed sign-ins for {accounts} different accounts from one IP in 15 minutes",
              details={"accounts": accounts})


def after_search(request: Request, user: User, kind: str) -> None:
    s = get_settings()
    limit = s.mon_searches_per_hour if kind == "search" else s.mon_reports_per_hour
    action = "unusual_search" if kind == "search" else "unusual_reports"
    hit = ratelimit.bump(f"mon:{kind}:{user.id}", limit, 3600)
    if hit.count == limit + 1:
        event_now(action, user=user, request=request, severity="warning",
                  outcome=f"more than {limit} {'searches' if kind == 'search' else 'report views'} in an hour",
                  details={"threshold": limit})


def after_denied(request: Request, status: int, user: User | None = None) -> None:
    """Called for 401/403 responses on /api: an alert on a burst from one IP."""
    s = get_settings()
    ip = audit.client_ip(request)
    if not ip:
        return
    hit = ratelimit.bump(f"mon:denied:{ip}", s.mon_denied_per_10min, 600)
    if hit.count == s.mon_denied_per_10min + 1:
        event_now("access_denied_burst", user=user, request=request, severity="warning", query=ip,
                  outcome=f"more than {s.mon_denied_per_10min} refused requests in 10 minutes",
                  details={"last_status": status, "path": request.url.path[:100]})


def admin_route_denied(request: Request, user: User) -> None:
    if ratelimit.first_in_window(f"adminprobe:{user.id}", 600):
        event_now("admin_route_denied", user=user, request=request, severity="warning",
                  query=request.url.path[:100], outcome="a non-administrator requested an administrator route")
