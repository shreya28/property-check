"""
Authentication and authorisation.

- Passwords: Argon2id (argon2-cffi defaults), rehashed when parameters change.
- Sessions: a random 256-bit token in an httpOnly, SameSite=Strict cookie (named __Host-pc_session
  over HTTPS). The database stores only its SHA-256, so a database leak doesn't leak live sessions.
  Each session has an absolute lifetime (shorter for officials and administrators), an idle timeout,
  and its token is rotated every few minutes. Users can list and end their sessions.
- Two-factor: roles in PC_MFA_REQUIRED_ROLES must pass a TOTP check at sign-in. Until such a user
  has set up two-factor, their session is restricted to setting it up (see RESTRICTED_PATHS).
- CSRF: every state-changing request must send the session's CSRF token in the X-CSRF-Token header
  (compared in constant time). SameSite=Strict is a second layer.
- Lockout: after N failed logins (wrong password or wrong two-factor code) the account is locked
  for a while.
"""
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from . import audit
from .config import get_settings
from .db import get_db
from .models import User, UserSession

LEGACY_COOKIE = "pc_session"
CSRF_HEADER = "X-CSRF-Token"
MIN_PASSWORD = 12
ROTATION_GRACE_SECONDS = 60
TOUCH_SECONDS = 60
# A restricted session (two-factor required but not set up) can only reach these.
RESTRICTED_PATHS = ("/api/me", "/api/auth/logout", "/api/security/me", "/api/security/mfa/setup",
                    "/api/security/mfa/confirm")
_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("not-a-real-password-used-for-timing-only")


def cookie_name() -> str:
    """__Host- cookies must be Secure, path=/ and host-only: the browser refuses anything else."""
    return "__Host-pc_session" if get_settings().cookie_secure else LEGACY_COOKIE


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def check_password_policy(password: str, email: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters.")
    if len(password) > 1024:
        raise ValueError("Password must be at most 1024 characters.")
    if password.lower() == email.lower() or password.lower() in email.lower():
        raise ValueError("Password must not contain the email address.")


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_sha = sha


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LoginError(Exception):
    def __init__(self, message: str, status_code: int = status.HTTP_401_UNAUTHORIZED, user: User | None = None,
                 locked_now: bool = False):
        self.message, self.status_code, self.user, self.locked_now = message, status_code, user, locked_now


GENERIC_LOGIN_ERROR = "Email or password is incorrect."


def register_failure(db: Session, user: User) -> bool:
    """Count a failed password or two-factor code. Returns True if this failure locked the account."""
    s = get_settings()
    user.failed_logins += 1
    if user.failed_logins >= s.max_failed_logins:
        user.locked_until = _now() + timedelta(minutes=s.lockout_minutes)
        user.failed_logins = 0
        return True
    return False


def is_locked(user: User) -> bool:
    return bool(user.locked_until and user.locked_until > _now())


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or not user.is_active:
        try:  # spend the same time as a real check so timing doesn't reveal which emails exist
            _hasher.verify(_DUMMY_HASH, password)
        except VerificationError:
            pass
        raise LoginError(GENERIC_LOGIN_ERROR)
    if is_locked(user):
        raise LoginError("Too many failed attempts. Try again later.", status.HTTP_429_TOO_MANY_REQUESTS, user)
    try:
        _hasher.verify(user.password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        locked = register_failure(db, user)
        db.commit()
        raise LoginError(GENERIC_LOGIN_ERROR, user=user, locked_now=locked)
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    return user


def privileged(user: User) -> bool:
    return user.role in ("official", "admin")


def _lifetime(user: User) -> timedelta:
    s = get_settings()
    return timedelta(hours=s.session_hours_privileged if privileged(user) else s.session_hours)


def _ua(request: Request | None) -> str:
    return (request.headers.get("user-agent", "") if request else "")[:200]


def start_session(db: Session, user: User, request: Request | None = None, *, mfa_verified: bool = False,
                  restricted: str | None = None, method: str = "password") -> tuple[str, UserSession]:
    """A new session (new token, new CSRF token, new family). The caller commits."""
    now = _now()
    token = secrets.token_urlsafe(32)
    sess = UserSession(token_hash=sha(token), user_id=user.id, csrf_token=secrets.token_urlsafe(32),
                       expires_at=now + _lifetime(user), family_id=uuid.uuid4(), started_at=now,
                       last_seen_at=now, ip=audit.client_ip(request), user_agent=_ua(request),
                       auth_method=method[:40], mfa_verified_at=now if mfa_verified else None,
                       restricted=restricted, suspicious=[])
    db.execute(delete(UserSession).where(UserSession.expires_at < now))  # housekeeping
    db.add(sess)
    db.flush()
    _enforce_session_cap(db, user)
    user.failed_logins, user.locked_until, user.last_login_at = 0, None, now
    return token, sess


def _enforce_session_cap(db: Session, user: User) -> None:
    cap = get_settings().max_sessions_per_user
    fams = db.execute(select(UserSession.family_id, UserSession.started_at)
                      .where(UserSession.user_id == user.id, UserSession.replaced_at.is_(None))
                      .order_by(UserSession.started_at.desc())).all()
    for fam, _ in fams[cap:]:
        db.execute(delete(UserSession).where(UserSession.family_id == fam))


def end_session(db: Session, token: str | None) -> None:
    if token:
        row = db.get(UserSession, sha(token))
        if row:
            db.execute(delete(UserSession).where(UserSession.family_id == row.family_id))
        db.commit()


def revoke_family(db: Session, user_id, family_id) -> int:
    return db.execute(delete(UserSession).where(UserSession.user_id == user_id,
                                                UserSession.family_id == family_id)).rowcount


def revoke_all(db: Session, user_id, keep_family=None) -> int:
    q = delete(UserSession).where(UserSession.user_id == user_id)
    if keep_family is not None:
        q = q.where(UserSession.family_id != keep_family)
    return db.execute(q).rowcount


def rotate(db: Session, sess: UserSession) -> tuple[str, UserSession]:
    """Replace the session token (same family, same absolute expiry). The old one lingers briefly."""
    now = _now()
    token = secrets.token_urlsafe(32)
    new = UserSession(token_hash=sha(token), user_id=sess.user_id, csrf_token=sess.csrf_token,
                      expires_at=sess.expires_at, family_id=sess.family_id, started_at=sess.started_at,
                      last_seen_at=now, ip=sess.ip, user_agent=sess.user_agent, auth_method=sess.auth_method,
                      mfa_verified_at=sess.mfa_verified_at, restricted=sess.restricted,
                      suspicious=list(sess.suspicious or []))
    sess.replaced_at = now
    sess.expires_at = min(sess.expires_at, now + timedelta(seconds=ROTATION_GRACE_SECONDS))
    db.add(new)
    return token, new


def elevate(db: Session, sess: UserSession) -> tuple[str, UserSession]:
    """After a privilege change (two-factor just set up): new token and CSRF token, mark verified."""
    token, new = rotate(db, sess)
    new.csrf_token = secrets.token_urlsafe(32)
    new.mfa_verified_at, new.restricted = _now(), None
    sess.expires_at = _now()    # no grace for the pre-elevation token
    return token, new


@dataclass
class Principal:
    user: User
    session: UserSession


def _restriction(user: User, sess: UserSession) -> str | None:
    if sess.restricted:
        return sess.restricted
    if user.role in get_settings().mfa_roles and sess.mfa_verified_at is None:
        return "mfa_enrolment"     # the policy changed after this session started
    return None


def _check_drift(db: Session, request: Request, user: User, sess: UserSession) -> None:
    """Flag a session whose IP or browser changed mid-session (a sign of a stolen cookie)."""
    reasons = []
    ip, ua = audit.client_ip(request), _ua(request)
    if sess.ip and ip and ip != sess.ip and "ip_changed" not in (sess.suspicious or []):
        reasons.append("ip_changed")
    if sess.user_agent and ua and ua != sess.user_agent and "user_agent_changed" not in (sess.suspicious or []):
        reasons.append("user_agent_changed")
    if reasons:
        db.execute(update(UserSession).where(UserSession.family_id == sess.family_id)
                   .values(suspicious=list(sess.suspicious or []) + reasons))
        from . import security
        security.event(db, "session_suspicious", user=user, request=request,
                       severity="high" if "user_agent_changed" in reasons else "warning",
                       outcome=", ".join(reasons), details={"reasons": reasons, "session_ip": sess.ip})
        db.commit()
        db.refresh(sess)


def current_principal(request: Request, db: Session = Depends(get_db)) -> Principal:
    token = request.cookies.get(cookie_name())
    if token:
        sess = db.get(UserSession, sha(token))
        now = _now()
        if sess and sess.expires_at > now:
            idle = timedelta(minutes=get_settings().session_idle_minutes)
            if sess.last_seen_at and now - sess.last_seen_at > idle and sess.replaced_at is None:
                db.execute(delete(UserSession).where(UserSession.family_id == sess.family_id))
                db.commit()
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Your session timed out. Sign in again.")
            user = db.get(User, sess.user_id)
            if user and user.is_active:
                _check_drift(db, request, user, sess)
                restriction = _restriction(user, sess)
                if restriction and request.url.path not in RESTRICTED_PATHS:
                    raise HTTPException(status.HTTP_403_FORBIDDEN,
                                        "Set up two-factor authentication before using Property Check.",
                                        headers={"X-Denial-Code": "mfa_enrolment_required"})
                if sess.replaced_at is None:
                    rotate_after = timedelta(minutes=get_settings().session_rotate_minutes)
                    if now - (sess.created_at or now) >= rotate_after:
                        new_token, sess = rotate(db, sess)
                        db.commit()
                        request.state.new_session_token = new_token
                    elif not sess.last_seen_at or (now - sess.last_seen_at).total_seconds() > TOUCH_SECONDS:
                        sess.last_seen_at = now
                        db.commit()
                return Principal(user, sess)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in to continue.")


def require_roles(*roles: str):
    def dep(request: Request, principal: Principal = Depends(current_principal)) -> Principal:
        if principal.user.role not in roles:
            if roles == ("admin",):
                from . import security
                security.admin_route_denied(request, principal.user)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your role can't do this.")
        return principal
    return dep


def require_csrf(request: Request, principal: Principal = Depends(current_principal)) -> Principal:
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent or not hmac.compare_digest(sent, principal.session.csrf_token):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing or invalid CSRF token. Reload the page.")
    return principal


def require_mfa_session(principal: Principal = Depends(require_csrf)) -> Principal:
    """Privilege changes need a session that passed two-factor at sign-in (step-up)."""
    if principal.session.mfa_verified_at is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Sign in with two-factor authentication to change privileges.",
                            headers={"X-Denial-Code": "mfa_session_required"})
    return principal
