"""Rate limits, brute force, monitoring, privilege changes, input validation and HTTP hardening."""
import base64
import logging
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from property_check import db, logsafe
from property_check.api import create_app
from property_check.config import get_settings
from property_check.models import AuditEntry, Organisation, User, UserSession

from .conftest import PASSWORD, login


@pytest.fixture
def limits(monkeypatch):
    """Fresh counters, not too close to a minute boundary, and a setter for limit settings."""
    with db.engine().begin() as c:
        c.execute(text("DELETE FROM rate_counters"))
    left = 60 - time.time() % 60
    if left < 4:
        time.sleep(left + 0.2)
    s = get_settings()

    def set_(**kw):
        for k, v in kw.items():
            monkeypatch.setattr(s, k, v)
    return set_


def _events(action, **where):
    with db.session() as s:
        q = select(AuditEntry).where(AuditEntry.action == action)
        for k, v in where.items():
            q = q.where(getattr(AuditEntry, k) == v)
        return s.scalars(q).all()


def _uid(email):
    with db.session() as s:
        return s.scalar(select(User.id).where(User.email == email))


# ---------------------------------------------------------------- rate limits and brute force
def test_login_is_rate_limited_per_account(client, make_user, limits):
    limits(rl_login_per_account_15min=3)
    email = make_user("citizen")
    client.cookies.clear()
    codes = [client.post("/api/auth/login", json={"email": email, "password": "wrong password!"}).status_code
             for _ in range(4)]
    assert codes[:3] == [401, 401, 401] and codes[3] == 429
    r = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert len(_events("rate_limited", query="login")) == 1        # recorded once per window, not per request


def test_login_is_rate_limited_per_ip(client, make_user, limits):
    limits(rl_login_per_ip_15min=3)
    client.cookies.clear()
    codes = [client.post("/api/auth/login", json={"email": make_user("citizen"), "password": "nope nope nope"}).status_code
             for _ in range(4)]
    assert codes == [401, 401, 401, 429]


def test_search_is_rate_limited_per_user_and_per_ip(signed_in, limits):
    limits(rl_search_per_user_minute=3)
    c, _ = signed_in("citizen")
    codes = [c.get("/api/search", params={"q": "B-214 Dwarka Sector 12", "purpose": "purchase"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    limits(rl_search_per_user_minute=100, rl_search_per_ip_minute=2)
    c2, _ = signed_in("bank")
    codes = [c2.get("/api/search", params={"q": "B-214 Dwarka Sector 12", "purpose": "purchase"}).status_code for _ in range(2)]
    assert 429 in codes          # the IP already used its allowance above


def test_every_api_route_has_a_per_ip_ceiling(client, make_user, limits):
    login(client, make_user("citizen"))
    limits(rl_api_per_ip_minute=5)
    codes = [client.get("/api/me").status_code for _ in range(7)]
    assert codes[-1] == 429 and codes[0] == 200
    assert client.get("/").status_code == 200          # static pages aren't counted


def test_rate_limiting_can_be_disabled_only_by_setting(client, make_user, limits):
    limits(rl_login_per_account_15min=1, rate_limit_enabled=False)
    email = make_user("citizen")
    for _ in range(3):
        assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200


def test_lockout_and_credential_stuffing_alerts(client, make_user, limits):
    limits(mon_stuffing_accounts_per_ip=3)
    email = make_user("citizen")
    client.cookies.clear()
    for _ in range(get_settings().max_failed_logins):
        client.post("/api/auth/login", json={"email": email, "password": "wrong password!"})
    assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 429
    assert _events("account_locked", user_id=_uid(email))
    for _ in range(3):
        client.post("/api/auth/login", json={"email": make_user("citizen"), "password": "wrong password!"})
    stuffing = _events("credential_stuffing")
    assert stuffing and stuffing[-1].details["severity"] == "high"


def test_unusual_search_volume_raises_an_alert(signed_in, limits):
    limits(mon_searches_per_hour=2)
    c, _ = signed_in("bank")
    for _ in range(3):
        c.get("/api/search", params={"q": "B-214 Dwarka Sector 12", "purpose": "purchase"})
    me = c.get("/api/me").json()["user"]["email"]
    assert _events("unusual_search", user_id=_uid(me))


def test_bursts_of_refused_requests_raise_an_alert(signed_in, limits):
    limits(mon_denied_per_10min=3)
    c, _ = signed_in("citizen")
    for _ in range(5):
        c.get("/api/audit")
    assert _events("access_denied_burst")
    assert len(_events("admin_route_denied", user_id=_uid(c.get("/api/me").json()["user"]["email"]))) == 1


# ---------------------------------------------------------------- privilege changes
def _admin(client, make_user):
    email = make_user("admin")
    return email, login(client, email)


def test_non_admins_cannot_reach_security_administration(signed_in):
    for role in ("citizen", "bank", "official"):
        c, csrf = signed_in(role)
        assert c.get("/api/admin/security/overview").status_code == 403
        assert c.get("/api/admin/users").status_code == 403
        assert c.get("/api/admin/security/sessions").status_code == 403
        target = str(_uid(c.get("/api/me").json()["user"]["email"]))
        assert c.post(f"/api/admin/users/{target}/role", json={"role": "admin", "note": "escalate"},
                      headers={"X-CSRF-Token": csrf}).status_code == 403


def test_admin_changes_a_role_and_the_users_sessions_end(client, make_user, database):
    victim = make_user("citizen")
    with TestClient(create_app()) as vc:
        login(vc, victim)
        _, csrf = _admin(client, make_user)
        uid = str(_uid(victim))
        assert client.post(f"/api/admin/users/{uid}/role", json={"role": "bank", "note": "no org"},
                           headers={"X-CSRF-Token": csrf}).status_code == 400   # bank users need an organisation
        assert client.post(f"/api/admin/users/{uid}/role", json={"role": "admin", "note": "x"},
                           headers={"X-CSRF-Token": csrf}).status_code == 422   # reason too short
        r = client.post(f"/api/admin/users/{uid}/role", json={"role": "admin", "note": "new platform admin"},
                        headers={"X-CSRF-Token": csrf})
        assert r.status_code == 200 and vc.get("/api/me").status_code == 401
    ev = _events("user_role_changed", query=victim)[-1]
    assert ev.details["from"] == "citizen" and ev.details["to"] == "admin" and ev.details["severity"] == "high"


def test_admin_cannot_change_their_own_access(client, make_user):
    email, csrf = _admin(client, make_user)
    me = str(_uid(email))
    for path, body in ((f"/api/admin/users/{me}/role", {"role": "citizen", "note": "oops"}),
                       (f"/api/admin/users/{me}/active", {"active": False, "note": "oops"}),
                       (f"/api/admin/users/{me}/mfa-reset", {"note": "oops"})):
        assert client.post(path, json=body, headers={"X-CSRF-Token": csrf}).status_code == 409


def test_privilege_changes_need_a_two_factor_session(client, make_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_required_roles", "official")    # admins not forced to use 2FA
    email = make_user("admin", mfa=False)
    csrf = login(client, email)
    target = str(_uid(make_user("citizen")))
    r = client.post(f"/api/admin/users/{target}/active", json={"active": False, "note": "leaver"},
                    headers={"X-CSRF-Token": csrf})
    assert r.status_code == 403 and r.headers["x-denial-code"] == "mfa_session_required"
    r = client.post("/api/admin/users/organisation", json={"email": "x@example.test", "organisation_id": None,
                                                           "note": "move"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 403


def test_deactivate_reset_two_factor_and_unlock(client, make_user):
    _, csrf = _admin(client, make_user)
    official = make_user("official")
    uid = str(_uid(official))
    users = {u["email"]: u for u in client.get("/api/admin/users").json()["users"]}
    assert users[official]["mfa"] and users[official]["mfa_required"]
    assert client.post(f"/api/admin/users/{uid}/mfa-reset", json={"note": "lost phone, verified by call"},
                       headers={"X-CSRF-Token": csrf}).status_code == 200
    assert not {u["email"]: u for u in client.get("/api/admin/users").json()["users"]}[official]["mfa"]
    assert client.post(f"/api/admin/users/{uid}/active", json={"active": False, "note": "left the department"},
                       headers={"X-CSRF-Token": csrf}).status_code == 200
    with TestClient(create_app()) as other:
        assert other.post("/api/auth/login", json={"email": official, "password": PASSWORD}).status_code == 401
    with db.session() as s:
        s.execute(text("UPDATE users SET locked_until = now() + interval '1 hour' WHERE id = :u"), {"u": uid})
        s.commit()
    assert client.post(f"/api/admin/users/{uid}/unlock", json={"note": "confirmed by phone"},
                       headers={"X-CSRF-Token": csrf}).status_code == 200
    for action in ("mfa_reset", "user_active_changed", "user_unlocked"):
        assert _events(action, query=official)


def test_suspending_an_organisation_ends_its_users_sessions(client, make_user, database):
    with db.session() as s:
        org = Organisation(name="Suspended Bank (synthetic)", kind="bank")
        s.add(org)
        s.commit()
        org_id = org.id
    banker = make_user("bank", org=("Suspended Bank (synthetic)", "bank"))
    with TestClient(create_app()) as bc:
        login(bc, banker)
        _, csrf = _admin(client, make_user)
        r = client.post(f"/api/admin/organisations/{org_id}/active", json={"active": False, "note": "contract ended"},
                        headers={"X-CSRF-Token": csrf})
        assert r.status_code == 200 and bc.get("/api/me").status_code == 401


def test_admin_can_end_another_users_session(client, make_user, database):
    victim = make_user("citizen")
    with TestClient(create_app()) as vc:
        login(vc, victim)
        _, csrf = _admin(client, make_user)
        sess = next(s for s in client.get("/api/admin/security/sessions").json()["sessions"] if s["user"] == victim)
        assert client.post(f"/api/admin/security/sessions/{sess['id']}/revoke", json={"note": "suspicious"},
                           headers={"X-CSRF-Token": csrf}).status_code == 200
        assert vc.get("/api/me").status_code == 401


def test_security_dashboard_reports_and_is_audited(client, make_user):
    email, _ = _admin(client, make_user)
    make_user("official", mfa=False)
    r = client.get("/api/admin/security/overview", params={"hours": 24})
    assert r.status_code == 200
    d = r.json()
    assert {"failed_logins", "locked_accounts", "rate_limited", "privilege_changes", "alerts",
            "users_without_required_mfa"} <= set(d["summary"])
    assert d["summary"]["users_without_required_mfa"] >= 1 and d["config"]["mfa_keys_configured"]
    assert all(e["severity"] in ("info", "warning", "high") for e in d["events"])
    assert _events("security_viewed", user_id=_uid(email))
    high = client.get("/api/admin/security/overview", params={"severity": "high"}).json()["events"]
    assert all(e["severity"] == "high" for e in high)


# ---------------------------------------------------------------- input validation and request limits
def test_unknown_fields_are_rejected_and_values_never_echoed(client):
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"email": "a@example.test", "password": "S3cret-Value-123", "role": "admin"})
    assert r.status_code == 422
    assert "S3cret-Value-123" not in r.text and '"input"' not in r.text
    r = client.post("/api/auth/login", json={"email": "a@example.test", "password": "x" * 2000})
    assert r.status_code == 422 and "xxxx" not in r.text


def test_oversized_bodies_and_query_strings_are_refused(client, make_user):
    client.cookies.clear()
    big = '{"email": "a@example.test", "password": "' + "x" * (get_settings().max_body_bytes + 10) + '"}'
    r = client.post("/api/auth/login", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    chunks = (b"x" * 100_000 for _ in range(15))            # no Content-Length: counted as it arrives
    r = client.post("/api/auth/login", content=chunks, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert client.get("/api/search", params={"q": "a" * 3000}).status_code == 414


def test_injection_attempts_are_just_data(signed_in):
    c, _ = signed_in("bank")
    for q in ("' OR 1=1 --", "x'; DROP TABLE users; --", "<script>alert(1)</script>"):
        r = c.get("/api/search", params={"q": q, "purpose": "loan"})     # a bank may search names for lending
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/json"), r.text
    with db.session() as s:
        assert s.scalar(text("SELECT count(*) FROM users")) > 0
    c.cookies.clear()
    r = c.post("/api/auth/login", json={"email": "' OR '1'='1", "password": "' OR '1'='1"})
    assert r.status_code == 401


def test_pdfs_with_active_content_are_refused(signed_in):
    c, csrf = signed_in("citizen")
    ref = c.post("/api/privacy/requests", json={"kind": "access", "subject": "My data", "description": "Please"},
                 headers={"X-CSRF-Token": csrf}).json()["ref"]
    evil = b"%PDF-1.7\n1 0 obj << /Type /Action /S /JavaScript /JS (app.alert(1)) >> endobj\n%%EOF"
    r = c.post(f"/api/privacy/requests/{ref}/documents",
               json={"filename": "x.pdf", "content_base64": base64.b64encode(evil).decode()},
               headers={"X-CSRF-Token": csrf})
    assert r.status_code == 415
    ok = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
    r = c.post(f"/api/privacy/requests/{ref}/documents",
               json={"filename": "x.pdf", "content_base64": base64.b64encode(ok).decode()},
               headers={"X-CSRF-Token": csrf})
    assert r.status_code in (200, 201), r.text
    doc = r.json()["id"]
    dl = c.get(f"/api/privacy/requests/{ref}/documents/{doc}")
    assert "sandbox" in dl.headers["content-security-policy"] and dl.headers["content-disposition"].startswith("attachment")


# ---------------------------------------------------------------- HTTP hardening
def test_hardened_headers(client, monkeypatch):
    r = client.get("/")
    for h, v in (("cross-origin-opener-policy", "same-origin"), ("cross-origin-resource-policy", "same-origin"),
                 ("x-permitted-cross-domain-policies", "none"), ("referrer-policy", "no-referrer")):
        assert r.headers[h] == v
    assert "object-src 'none'" in r.headers["content-security-policy"]
    assert "strict-transport-security" not in r.headers           # plain http in tests
    assert "server" not in {k.lower() for k in r.headers if r.headers[k].lower().startswith("uvicorn")}
    monkeypatch.setattr(get_settings(), "cookie_secure", True)
    assert client.get("/").headers["strict-transport-security"].startswith("max-age=31536000")


def test_no_cross_origin_access_by_default(client):
    r = client.get("/api/me", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    r = client.options("/api/auth/login", headers={"Origin": "https://evil.example",
                                                   "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in r.headers


def test_csrf_is_required_on_every_security_write(signed_in, make_user):
    c, _ = signed_in("citizen")
    for path in ("/api/security/mfa/setup", "/api/security/mfa/confirm", "/api/security/mfa/disable",
                 "/api/security/mfa/recovery-codes", "/api/security/sessions/revoke-all"):
        assert c.post(path, json={"code": "123456"} if "mfa/" in path and "setup" not in path else {},
                      headers={"X-CSRF-Token": "forged"}).status_code == 403, path


def test_unauthenticated_access_is_refused(client):
    client.cookies.clear()
    for path in ("/api/security/me", "/api/admin/security/overview", "/api/admin/users", "/api/admin/security/sessions"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/security/mfa/setup").status_code == 401


# ---------------------------------------------------------------- logs
def test_secrets_are_masked_in_logs():
    logsafe.register_secret("Zx9-very-secret-value")
    samples = {
        'login {"email": "a@b.c", "password": "hunter2-hunter2"}': "hunter2",
        "postgresql+psycopg://pc:dbpass-123@db/property_check": "dbpass-123",
        "Authorization: Bearer abc.def.ghi": "abc.def",
        "GET /cb?code=authcode123&state=xyz token=tok-999": "tok-999",
        "cookie pc_session=sessiontokenvalue; other=1": "sessiontokenvalue",
        "failed with Zx9-very-secret-value in it": "Zx9-very-secret-value",
    }
    for line, secret in samples.items():
        assert secret not in logsafe.redact(line), line


def test_sign_in_never_logs_passwords_or_codes(client, make_user, caplog):
    email = make_user("citizen", mfa=True)
    caplog.set_level(logging.DEBUG)
    logsafe.install()
    client.cookies.clear()
    client.post("/api/auth/login", json={"email": email, "password": "wrong-pass-zz9"})
    client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    client.post("/api/auth/mfa", json={"code": "000000"})
    assert "wrong-pass-zz9" not in caplog.text and PASSWORD not in caplog.text
    rec = logging.LogRecord("x", logging.WARNING, "", 0, "connect %s", ("postgresql://u:pw-secret@h/d",), None)
    logsafe.RedactFilter().filter(rec)
    assert "pw-secret" not in rec.getMessage()


def test_session_tokens_are_not_in_the_audit_log(client, make_user):
    email = make_user("citizen")
    login(client, email)
    token = client.cookies.get("pc_session")
    with db.session() as s:
        blob = " ".join(f"{a.query} {a.outcome} {a.details}" for a in s.scalars(select(AuditEntry)))
        rows = s.scalars(select(UserSession.csrf_token)).all()
    assert token not in blob and not any(c in blob for c in rows[:50])
