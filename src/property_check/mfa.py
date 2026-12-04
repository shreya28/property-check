"""
Two-factor authentication: TOTP (RFC 6238, SHA-1, 6 digits, 30-second steps), the format every
authenticator app supports, plus single-use recovery codes.

- Secrets are random 160-bit values, stored encrypted with Fernet (AES-128-CBC + HMAC-SHA256)
  under PC_MFA_ENCRYPTION_KEYS. Several keys can be given, newest first: the newest encrypts,
  all decrypt, and `property-check security rotate-mfa-keys` re-encrypts everything with the newest.
- A code is accepted for the current step and one step either side (clock drift), and only if
  its step is newer than the last one used: a code can't be replayed.
- Recovery codes: ten 80-bit codes shown once. Only their SHA-256 is stored (80 bits can't be
  brute-forced from a hash); a database trigger stops a used code being reset.
- Enrolment: a pending secret is confirmed with a valid code before two-factor turns on.
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import secretstore
from .config import get_settings
from .models import RecoveryCode, User, UserMFA

KEY_NAME = "PC_MFA_ENCRYPTION_KEYS"
STEP, DIGITS, DRIFT = 30, 6, 1
RECOVERY_CODES = 10
PENDING_MINUTES = 15


class MFAError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "mfa_error"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------- keys
def _keys() -> list[bytes]:
    raw = secretstore.get(KEY_NAME) or ""
    keys = [k.strip().encode() for k in raw.split(",") if k.strip()]
    for k in keys:
        Fernet(k)   # raises ValueError on a malformed key
    return keys


def available() -> bool:
    try:
        return bool(_keys())
    except ValueError:
        return False


def _fernet() -> MultiFernet:
    try:
        keys = _keys()
    except ValueError:
        raise MFAError("Two-factor authentication is misconfigured (an encryption key is malformed). "
                       "Tell your administrator.", 503, "mfa_unavailable") from None
    if not keys:
        raise MFAError("Two-factor authentication isn't set up on this server yet (no encryption key). "
                       "Tell your administrator.", 503, "mfa_unavailable")
    return MultiFernet([Fernet(k) for k in keys])


def new_key() -> str:
    return Fernet.generate_key().decode()


def _enc(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def _dec(blob: str) -> str:
    try:
        return _fernet().decrypt(blob.encode()).decode()
    except InvalidToken:
        raise MFAError("This account's two-factor secret can't be decrypted with the configured keys. "
                       "An administrator must reset two-factor for it.", 503, "mfa_key_mismatch") from None


# ---------------------------------------------------------------------------- TOTP
def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key_bytes(secret: str) -> bytes:
    return base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)


def totp(secret: str, step: int) -> str:
    mac = hmac.new(_key_bytes(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    value = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** DIGITS
    return str(value).zfill(DIGITS)


def current_step(at: float | None = None) -> int:
    return int((time.time() if at is None else at) // STEP)


def match_step(secret: str, code: str, at: float | None = None) -> int | None:
    """The time step the code belongs to (within the drift window), or None. Constant-time compares."""
    code = code.strip().replace(" ", "")
    if not (len(code) == DIGITS and code.isdigit()):
        return None
    now = current_step(at)
    found = None
    for step in range(now - DRIFT, now + DRIFT + 1):
        if hmac.compare_digest(totp(secret, step), code):
            found = step
    return found


def provisioning_uri(email: str, secret: str) -> str:
    issuer = get_settings().mfa_issuer
    label = quote(f"{issuer}:{email}")
    return "otpauth://totp/" + label + "?" + urlencode(
        {"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": DIGITS, "period": STEP})


def qr_svg_data_uri(uri: str) -> str:
    import segno
    return segno.make(uri, error="m").svg_data_uri(scale=5, border=2)


# ---------------------------------------------------------------------------- recovery codes
def _hash_code(code: str) -> str:
    return hashlib.sha256(code.replace("-", "").replace(" ", "").upper().encode()).hexdigest()


def _new_recovery_code() -> str:
    raw = base64.b32encode(secrets.token_bytes(10)).decode()      # 80 bits -> 16 characters
    return "-".join(raw[i:i + 4] for i in range(0, 16, 4))


def issue_recovery_codes(db: Session, user: User) -> list[str]:
    db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user.id))
    codes = [_new_recovery_code() for _ in range(RECOVERY_CODES)]
    db.add_all(RecoveryCode(user_id=user.id, code_hash=_hash_code(c)) for c in codes)
    return codes


def recovery_codes_left(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(RecoveryCode)
                     .where(RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None))) or 0


# ---------------------------------------------------------------------------- state
def record(db: Session, user: User) -> UserMFA | None:
    return db.get(UserMFA, user.id)


def enabled(db: Session, user: User) -> bool:
    r = record(db, user)
    return bool(r and r.enabled_at and r.secret_enc)


def required(user: User) -> bool:
    return user.role in get_settings().mfa_roles


def status(db: Session, user: User) -> dict:
    on = enabled(db, user)
    return {"enabled": on, "required": required(user), "available": available(),
            "recovery_codes_left": recovery_codes_left(db, user) if on else 0,
            "enabled_at": record(db, user).enabled_at.isoformat() if on else None}


def begin_enrolment(db: Session, user: User) -> dict:
    if enabled(db, user):
        raise MFAError("Two-factor authentication is already on for this account.", 409, "mfa_already_enabled")
    secret = new_secret()
    r = record(db, user) or UserMFA(user_id=user.id)
    r.pending_secret_enc, r.pending_created_at = _enc(secret), _now()
    db.merge(r)
    uri = provisioning_uri(user.email, secret)
    return {"secret": secret, "uri": uri, "qr": qr_svg_data_uri(uri), "digits": DIGITS, "period": STEP}


def confirm_enrolment(db: Session, user: User, code: str) -> list[str]:
    r = record(db, user)
    if not r or not r.pending_secret_enc or not r.pending_created_at:
        raise MFAError("Start the set-up again.", 409, "mfa_no_pending")
    if (_now() - r.pending_created_at).total_seconds() > PENDING_MINUTES * 60:
        raise MFAError("The set-up expired. Start again.", 409, "mfa_pending_expired")
    secret = _dec(r.pending_secret_enc)
    step = match_step(secret, code)
    if step is None:
        raise MFAError("That code isn't right. Check the time on your phone and try the newest code.", 400,
                       "mfa_invalid_code")
    r.secret_enc, r.pending_secret_enc, r.pending_created_at = r.pending_secret_enc, None, None
    r.enabled_at, r.last_step = _now(), step
    return issue_recovery_codes(db, user)


def verify(db: Session, user: User, code: str) -> str:
    """Check a sign-in code. Returns 'totp' or 'recovery'; raises MFAError. The caller commits."""
    r = record(db, user)
    if not r or not r.enabled_at or not r.secret_enc:
        raise MFAError("Two-factor authentication isn't on for this account.", 409, "mfa_not_enabled")
    cleaned = code.strip().replace(" ", "")
    if len(cleaned.replace("-", "")) == 16:        # a recovery code
        row = db.scalar(select(RecoveryCode).where(RecoveryCode.user_id == user.id,
                                                   RecoveryCode.code_hash == _hash_code(cleaned))
                        .with_for_update())
        if row is None or row.used_at is not None:
            raise MFAError("That recovery code isn't valid or has already been used.", 401, "mfa_invalid_code")
        row.used_at = _now()
        return "recovery"
    db.refresh(r, with_for_update=True)           # serialise concurrent attempts on the same account
    step = match_step(_dec(r.secret_enc), cleaned)
    if step is None:
        raise MFAError("That code isn't right.", 401, "mfa_invalid_code")
    if step <= r.last_step:
        raise MFAError("That code has already been used. Wait for the next one.", 401, "mfa_replayed_code")
    r.last_step = step
    return "totp"


def disable(db: Session, user: User) -> None:
    db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user.id))
    db.execute(delete(UserMFA).where(UserMFA.user_id == user.id))


def rotate_keys(db: Session) -> int:
    """Re-encrypt every stored secret with the newest key. Returns how many rows changed."""
    f = _fernet()
    n = 0
    for r in db.scalars(select(UserMFA)).all():
        if r.secret_enc:
            r.secret_enc = f.rotate(r.secret_enc.encode()).decode()
            n += 1
        if r.pending_secret_enc:
            r.pending_secret_enc = f.rotate(r.pending_secret_enc.encode()).decode()
    return n
