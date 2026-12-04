"""Two-factor authentication: enrolment, sign-in, replay, recovery codes, enforcement, keys."""
import base64
import os

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from property_check import db, mfa
from property_check.config import get_settings
from property_check.models import AuditEntry, RecoveryCode, User, UserMFA, UserSession

from .conftest import MFA_SECRETS, PASSWORD, fresh_code, login


def _user(email):
    with db.session() as s:
        return s.scalar(select(User).where(User.email == email))


def _events(action, email=None):
    with db.session() as s:
        q = select(AuditEntry).where(AuditEntry.action == action)
        if email:
            q = q.join(User, User.id == AuditEntry.user_id).where(User.email == email)
        return s.scalars(q).all()


def _password_step(client, email, password=PASSWORD):
    client.cookies.clear()
    return client.post("/api/auth/login", json={"email": email, "password": password})


# ---------------------------------------------------------------- TOTP itself
def test_totp_matches_rfc6238_and_accepts_one_step_of_drift():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert mfa.totp(secret, 59 // 30) == "287082"            # RFC 6238 test vector (SHA-1, last 6 digits)
    assert mfa.totp(secret, 1111111109 // 30) == "081804"
    now = 1_700_000_000
    step = mfa.current_step(now)
    assert mfa.match_step(secret, mfa.totp(secret, step - 1), at=now) == step - 1
    assert mfa.match_step(secret, mfa.totp(secret, step + 1), at=now) == step + 1
    assert mfa.match_step(secret, mfa.totp(secret, step - 2), at=now) is None
    assert mfa.match_step(secret, "12345", at=now) is None and mfa.match_step(secret, "abcdef", at=now) is None


# ---------------------------------------------------------------- enrolment
def test_enrolment_with_qr_code_then_recovery_codes(client, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    assert client.post("/api/security/mfa/setup").status_code == 403            # CSRF needed
    r = client.post("/api/security/mfa/setup", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    setup = r.json()
    assert setup["uri"].startswith("otpauth://totp/") and "secret=" + setup["secret"] in setup["uri"]
    assert setup["qr"].startswith("data:image/svg+xml")
    bad = client.post("/api/security/mfa/confirm", json={"code": "000000"}, headers={"X-CSRF-Token": csrf})
    assert bad.status_code == 400 and not mfa.enabled(db.session(), _user(email))
    code = mfa.totp(setup["secret"], mfa.current_step())
    ok = client.post("/api/security/mfa/confirm", json={"code": code}, headers={"X-CSRF-Token": csrf})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert len(body["recovery_codes"]) == 10 and len(set(body["recovery_codes"])) == 10
    # The session was renewed: new CSRF token, and the old one no longer works.
    assert body["csrf"] != csrf
    assert client.post("/api/security/sessions/revoke-all", headers={"X-CSRF-Token": csrf}).status_code == 403
    me = client.get("/api/me").json()
    assert me["mfa"]["enabled"] and me["mfa"]["recovery_codes_left"] == 10 and me["session"]["mfa_verified"]
    # Stored encrypted; recovery codes only as hashes.
    with db.session() as s:
        row = s.get(UserMFA, _user(email).id)
        assert setup["secret"] not in row.secret_enc
        hashes = s.scalars(select(RecoveryCode.code_hash).where(RecoveryCode.user_id == row.user_id)).all()
        assert not any(c.replace("-", "") in h for c in body["recovery_codes"] for h in hashes)
    assert _events("mfa_enrolled", email)


def test_enrolment_cannot_start_twice_and_needs_the_server_key(client, make_user, monkeypatch):
    email = make_user("citizen", mfa=True)
    csrf = login(client, email)
    assert client.post("/api/security/mfa/setup", headers={"X-CSRF-Token": csrf}).status_code == 409
    other = make_user("citizen")
    csrf = login(client, other)
    monkeypatch.delenv("PC_MFA_ENCRYPTION_KEYS")
    r = client.post("/api/security/mfa/setup", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 503 and "encryption key" in r.json()["detail"]


# ---------------------------------------------------------------- sign-in
def test_sign_in_needs_the_code_and_issues_no_session_before_it(client, make_user):
    email = make_user("citizen", mfa=True)
    r = _password_step(client, email)
    assert r.status_code == 200 and r.json() == {"mfa_required": True}
    assert "pc_session" not in r.headers.get("set-cookie", "")
    assert client.get("/api/me").status_code == 401
    wrong = client.post("/api/auth/mfa", json={"code": "000000"})
    assert wrong.status_code == 401 and wrong.headers["x-denial-code"] == "mfa_invalid_code"
    assert _events("mfa_failed", email)
    ok = client.post("/api/auth/mfa", json={"code": fresh_code(email)})
    assert ok.status_code == 200 and ok.json()["session"]["mfa_verified"]
    assert client.get("/api/me").status_code == 200
    logins = [e for e in _events("login", email)]
    assert logins and logins[-1].details["mfa"] == "totp"


def test_mfa_step_needs_a_live_challenge(client):
    client.cookies.clear()
    assert client.post("/api/auth/mfa", json={"code": "123456"}).status_code == 401
    client.cookies.set("pc_mfa", "forged-challenge-token")
    assert client.post("/api/auth/mfa", json={"code": "123456"}).status_code == 401


def test_a_code_cannot_be_replayed(client, make_user):
    email = make_user("citizen", mfa=True)
    _password_step(client, email)
    code = fresh_code(email)
    assert client.post("/api/auth/mfa", json={"code": code}).status_code == 200
    _password_step(client, email)            # sign in again with the same code: refused
    r = client.post("/api/auth/mfa", json={"code": code})
    assert r.status_code == 401 and r.headers["x-denial-code"] == "mfa_replayed_code"


def test_too_many_wrong_codes_end_the_attempt_and_lock_the_account(client, make_user):
    email = make_user("citizen", mfa=True)
    _password_step(client, email)
    for _ in range(get_settings().mfa_max_attempts):
        client.post("/api/auth/mfa", json={"code": "000000"})
    # The challenge is gone: even the right code now needs a fresh password step.
    assert client.post("/api/auth/mfa", json={"code": fresh_code(email)}).status_code == 401
    # Wrong codes count towards the lockout like wrong passwords.
    assert _user(email).locked_until is not None
    assert _password_step(client, email).status_code == 429
    assert _events("account_locked", email)


def test_recovery_code_works_once(client, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    setup = client.post("/api/security/mfa/setup", headers={"X-CSRF-Token": csrf}).json()
    codes = client.post("/api/security/mfa/confirm", json={"code": mfa.totp(setup["secret"], mfa.current_step())},
                        headers={"X-CSRF-Token": csrf}).json()["recovery_codes"]
    _password_step(client, email)
    r = client.post("/api/auth/mfa", json={"code": codes[0].lower()})        # case and dashes don't matter
    assert r.status_code == 200 and r.json()["mfa"]["recovery_codes_left"] == 9
    assert _events("mfa_recovery_used", email)
    _password_step(client, email)
    reuse = client.post("/api/auth/mfa", json={"code": codes[0]})
    assert reuse.status_code == 401
    # The database refuses to make a used code usable again.
    with db.session() as s, pytest.raises(DBAPIError):
        s.execute(text("UPDATE mfa_recovery_codes SET used_at = NULL WHERE used_at IS NOT NULL"))
        s.flush()


def test_new_recovery_codes_need_a_current_code_and_replace_the_old(client, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    setup = client.post("/api/security/mfa/setup", headers={"X-CSRF-Token": csrf}).json()
    r = client.post("/api/security/mfa/confirm", json={"code": mfa.totp(setup["secret"], mfa.current_step())},
                    headers={"X-CSRF-Token": csrf})
    old, csrf = r.json()["recovery_codes"], r.json()["csrf"]
    MFA_SECRETS[email] = setup["secret"]
    assert client.post("/api/security/mfa/recovery-codes", json={"code": "000000"},
                       headers={"X-CSRF-Token": csrf}).status_code == 401
    new = client.post("/api/security/mfa/recovery-codes", json={"code": fresh_code(email)},
                      headers={"X-CSRF-Token": csrf}).json()["recovery_codes"]
    assert not set(old) & set(new)
    _password_step(client, email)
    assert client.post("/api/auth/mfa", json={"code": old[1]}).status_code == 401
    assert client.post("/api/auth/mfa", json={"code": new[1]}).status_code == 200


def test_turning_off_needs_a_code_and_is_refused_for_required_roles(client, make_user):
    email = make_user("citizen", mfa=True)
    csrf = login(client, email)
    assert client.post("/api/security/mfa/disable", json={"code": "000000"},
                       headers={"X-CSRF-Token": csrf}).status_code == 401
    r = client.post("/api/security/mfa/disable", json={"code": fresh_code(email)}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and not client.get("/api/me").json()["mfa"]["enabled"]
    official = make_user("official")
    csrf = login(client, official)
    r = client.post("/api/security/mfa/disable", json={"code": fresh_code(official)}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 403


# ---------------------------------------------------------------- enforcement
@pytest.mark.parametrize("role,blocked", [("official", "/api/review"), ("admin", "/api/audit")])
def test_required_roles_must_set_up_two_factor_before_anything_else(client, make_user, role, blocked):
    email = make_user(role, mfa=False)
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200 and r.json()["session"]["restricted"] == "mfa_enrolment"
    csrf = r.json()["csrf"]
    for path in (blocked, "/api/meta", "/api/privacy/notice", "/api/search?q=x&purpose=legal"):
        res = client.get(path)
        assert res.status_code == 403 and res.headers["x-denial-code"] == "mfa_enrolment_required", path
    assert client.get("/api/security/me").status_code == 200
    setup = client.post("/api/security/mfa/setup", headers={"X-CSRF-Token": csrf}).json()
    done = client.post("/api/security/mfa/confirm", json={"code": mfa.totp(setup["secret"], mfa.current_step())},
                       headers={"X-CSRF-Token": csrf})
    assert done.status_code == 200
    assert client.get(blocked).status_code == 200        # the renewed session is verified


def test_policy_change_applies_to_sessions_already_open(client, make_user, monkeypatch):
    email = make_user("citizen")
    login(client, email)
    assert client.get("/api/meta").status_code == 200
    monkeypatch.setattr(get_settings(), "mfa_required_roles", "citizen,official,admin")
    r = client.get("/api/meta")
    assert r.status_code == 403 and r.headers["x-denial-code"] == "mfa_enrolment_required"


# ---------------------------------------------------------------- keys
def test_keys_rotate_without_losing_secrets(make_user, monkeypatch):
    email = make_user("citizen", mfa=True)
    secret = MFA_SECRETS[email]
    old_keys = os.environ["PC_MFA_ENCRYPTION_KEYS"]
    new_key = Fernet.generate_key().decode()
    monkeypatch.setenv("PC_MFA_ENCRYPTION_KEYS", f"{new_key},{old_keys}")
    with db.session() as s:
        assert mfa.rotate_keys(s) >= 1
        s.commit()
    monkeypatch.setenv("PC_MFA_ENCRYPTION_KEYS", new_key)        # old key retired
    with db.session() as s:
        row = s.get(UserMFA, _user(email).id)
        assert mfa._dec(row.secret_enc) == secret
    monkeypatch.setenv("PC_MFA_ENCRYPTION_KEYS", Fernet.generate_key().decode())   # a wrong key fails safely
    with db.session() as s, pytest.raises(mfa.MFAError) as e:
        mfa._dec(s.get(UserMFA, _user(email).id).secret_enc)
    assert e.value.code == "mfa_key_mismatch"
    monkeypatch.setenv("PC_MFA_ENCRYPTION_KEYS", f"{old_keys},{new_key}")
    with db.session() as s:      # rotate back to the suite's key, so later tests can still decrypt
        mfa.rotate_keys(s)
        s.commit()


def test_malformed_key_is_reported_not_crashing(monkeypatch):
    monkeypatch.setenv("PC_MFA_ENCRYPTION_KEYS", "not-a-fernet-key")
    assert not mfa.available()
    with pytest.raises(mfa.MFAError) as e:
        mfa._enc("x")
    assert e.value.status == 503


def test_signed_in_session_rows_never_hold_the_raw_token(client, make_user):
    email = make_user("bank")
    login(client, email)
    token = client.cookies.get("pc_session")
    with db.session() as s:
        rows = s.scalars(select(UserSession.token_hash).where(UserSession.user_id == _user(email).id)).all()
    assert rows and token not in rows and all(len(r) == 64 for r in rows)
