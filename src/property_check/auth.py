"""
Authentication and authorisation.

- Passwords: Argon2id (argon2-cffi defaults), rehashed when parameters change.
- Sessions: a random 256-bit token in an httpOnly, SameSite=Strict cookie. The
  database stores only its SHA-256, so a database leak doesn't leak live sessions.
- CSRF: every state-changing request must send the session's CSRF token in the
  X-CSRF-Token header (compared in constant time). SameSite=Strict is a second layer.
- Lockout: after N failed logins the account is locked for a while.
"""
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .models import User, UserSession

COOKIE = "pc_session"
CSRF_HEADER = "X-CSRF-Token"
MIN_PASSWORD = 12
_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("not-a-real-password-used-for-timing-only")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def check_password_policy(password: str, email: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters.")
    if password.lower() == email.lower() or password.lower() in email.lower():
        raise ValueError("Password must not contain the email address.")


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LoginError(Exception):
    def __init__(self, message: str, status_code: int = status.HTTP_401_UNAUTHORIZED):
        self.message, self.status_code = message, status_code


GENERIC_LOGIN_ERROR = "Email or password is incorrect."


def authenticate(db: Session, email: str, password: str) -> User:
    s = get_settings()
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or not user.is_active:
        try:  # spend the same time as a real check so timing doesn't reveal which emails exist
            _hasher.verify(_DUMMY_HASH, password)
        except VerificationError:
            pass
        raise LoginError(GENERIC_LOGIN_ERROR)
    if user.locked_until and user.locked_until > _now():
        raise LoginError("Too many failed attempts. Try again later.", status.HTTP_429_TOO_MANY_REQUESTS)
    try:
        _hasher.verify(user.password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        user.failed_logins += 1
        if user.failed_logins >= s.max_failed_logins:
            user.locked_until = _now() + timedelta(minutes=s.lockout_minutes)
            user.failed_logins = 0
        db.commit()
        raise LoginError(GENERIC_LOGIN_ERROR)
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    user.failed_logins, user.locked_until, user.last_login_at = 0, None, _now()
    return user


def start_session(db: Session, user: User) -> tuple[str, UserSession]:
    token = secrets.token_urlsafe(32)
    sess = UserSession(token_hash=_sha(token), user_id=user.id, csrf_token=secrets.token_urlsafe(32),
                       expires_at=_now() + timedelta(hours=get_settings().session_hours))
    db.execute(delete(UserSession).where(UserSession.expires_at < _now()))  # housekeeping
    db.add(sess)
    db.commit()
    return token, sess


def end_session(db: Session, token: str | None) -> None:
    if token:
        db.execute(delete(UserSession).where(UserSession.token_hash == _sha(token)))
        db.commit()


@dataclass
class Principal:
    user: User
    session: UserSession


def current_principal(request: Request, db: Session = Depends(get_db)) -> Principal:
    token = request.cookies.get(COOKIE)
    if token:
        sess = db.get(UserSession, _sha(token))
        if sess and sess.expires_at > _now():
            user = db.get(User, sess.user_id)
            if user and user.is_active:
                return Principal(user, sess)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in to continue.")


def require_roles(*roles: str):
    def dep(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your role can't do this.")
        return principal
    return dep


def require_csrf(request: Request, principal: Principal = Depends(current_principal)) -> Principal:
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent or not hmac.compare_digest(sent, principal.session.csrf_token):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing or invalid CSRF token. Reload the page.")
    return principal
