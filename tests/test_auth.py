from sqlalchemy import select

from property_check.models import AuditEntry, User

from .conftest import PASSWORD, login


def test_endpoints_need_a_session(client):
    client.cookies.clear()
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/search", params={"q": "x", "purpose": "purchase"}).status_code == 401
    assert client.get("/api/property/P-000001", params={"purpose": "purchase"}).status_code == 401
    assert client.get("/api/review").status_code == 401


def test_password_is_stored_as_argon2id(session, make_user):
    email = make_user("citizen")
    user = session.scalar(select(User).where(User.email == email))
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in user.password_hash


def test_wrong_password_is_generic_and_audited(client, make_user, session):
    email = make_user("citizen")
    r = client.post("/api/auth/login", json={"email": email, "password": "wrong password here"})
    assert r.status_code == 401
    unknown = client.post("/api/auth/login", json={"email": "nobody@example.test", "password": "x"})
    assert unknown.status_code == 401
    assert r.json()["detail"] == unknown.json()["detail"]  # doesn't reveal which emails exist
    assert session.scalar(select(AuditEntry).where(AuditEntry.action == "login_failed", AuditEntry.query == email))


def test_account_locks_after_repeated_failures(client, make_user):
    email = make_user("citizen")
    for _ in range(5):
        client.post("/api/auth/login", json={"email": email, "password": "wrong password here"})
    r = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 429


def test_session_cookie_is_locked_down(client, make_user):
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"email": make_user("bank"), "password": PASSWORD})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert "csrf" in r.json()


def test_logout_needs_csrf_and_ends_the_session(client, make_user):
    client.cookies.clear()
    csrf = login(client, make_user("citizen"))
    assert client.post("/api/auth/logout").status_code == 403
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": "forged"}).status_code == 403
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/me").status_code == 401


def test_security_headers_on_every_response(client):
    r = client.get("/")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert client.head("/").status_code == 200  # uptime checkers often send HEAD


def test_access_log_drops_search_terms():
    import logging

    from property_check.cli import StripQueryFilter
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:1", "GET", "/api/search?q=Rajesh+Kumar+Sharma&purpose=loan", "1.1", 200), None)
    StripQueryFilter().filter(rec)
    assert "Rajesh" not in rec.getMessage() and "/api/search" in rec.getMessage()
