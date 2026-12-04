"""Sessions: listing, revocation, expiry, idle timeout, rotation, caps, suspicious changes, history."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from property_check import audit, auth, db
from property_check.api import create_app
from property_check.config import get_settings
from property_check.models import AuditEntry, User, UserSession

from .conftest import PASSWORD, login


@pytest.fixture
def client2(database):
    with TestClient(create_app()) as c:
        yield c


def _uid(email):
    with db.session() as s:
        return s.scalar(select(User.id).where(User.email == email))


def _rows(email):
    with db.session() as s:
        return s.scalars(select(UserSession).where(UserSession.user_id == _uid(email))).all()


def _age(email, **cols):
    with db.session() as s:
        s.execute(update(UserSession).where(UserSession.user_id == _uid(email)).values(**cols))
        s.commit()


def test_sessions_are_listed_and_one_can_be_ended(client, client2, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    login(client2, email)
    sessions = client.get("/api/security/me").json()["sessions"]
    assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
    other = next(s for s in sessions if not s["current"])
    assert {"ip", "user_agent", "started_at", "last_seen_at", "mfa"} <= set(other)
    r = client.post(f"/api/security/sessions/{other['id']}/revoke", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and not r.json()["signed_out"]
    assert client2.get("/api/me").status_code == 401
    assert client.get("/api/me").status_code == 200
    with db.session() as s:
        assert s.scalar(select(AuditEntry).where(AuditEntry.action == "session_revoked",
                                                 AuditEntry.user_id == _uid(email)))


def test_a_user_cannot_end_or_see_someone_elses_session(client, client2, make_user):
    a, b = make_user("citizen"), make_user("bank")
    csrf = login(client, a)
    login(client2, b)
    b_session = client2.get("/api/security/me").json()["sessions"][0]["id"]
    assert all(s["id"] != b_session for s in client.get("/api/security/me").json()["sessions"])
    r = client.post(f"/api/security/sessions/{b_session}/revoke", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 404
    assert client.post("/api/security/sessions/not-a-uuid/revoke", headers={"X-CSRF-Token": csrf}).status_code == 404
    assert client2.get("/api/me").status_code == 200


def test_revoke_all_others_then_all(client, client2, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    login(client2, email)
    assert client.post("/api/security/sessions/revoke-all").status_code == 403         # CSRF
    r = client.post("/api/security/sessions/revoke-all", json={"include_current": False}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and client2.get("/api/me").status_code == 401 and client.get("/api/me").status_code == 200
    login(client2, email)
    client.post("/api/security/sessions/revoke-all", json={"include_current": True}, headers={"X-CSRF-Token": csrf})
    assert client.get("/api/me").status_code == 401 and client2.get("/api/me").status_code == 401


def test_idle_sessions_time_out(client, make_user):
    email = make_user("citizen")
    login(client, email)
    idle = get_settings().session_idle_minutes
    _age(email, last_seen_at=datetime.now(timezone.utc) - timedelta(minutes=idle + 1))
    r = client.get("/api/me")
    assert r.status_code == 401 and "timed out" in r.json()["detail"]
    assert not _rows(email)


def test_absolute_expiry_and_shorter_privileged_sessions(client, make_user):
    citizen, official = make_user("citizen"), make_user("official")
    login(client, citizen)
    s = get_settings()
    c_row = _rows(citizen)[0]
    assert c_row.expires_at - c_row.started_at == timedelta(hours=s.session_hours)
    _age(citizen, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert client.get("/api/me").status_code == 401
    login(client, official)
    o_row = _rows(official)[0]
    assert o_row.expires_at - o_row.started_at == timedelta(hours=s.session_hours_privileged)
    assert s.session_hours_privileged < s.session_hours


def test_session_token_rotates_and_the_old_one_lapses(client, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    old = client.cookies.get("pc_session")
    _age(email, created_at=datetime.now(timezone.utc) - timedelta(minutes=get_settings().session_rotate_minutes + 1))
    r = client.get("/api/me")
    assert r.status_code == 200 and "pc_session=" in r.headers.get("set-cookie", "")
    new = client.cookies.get("pc_session")
    assert new and new != old
    rows = _rows(email)
    assert len(rows) == 2 and len({r.family_id for r in rows}) == 1
    replaced = next(r for r in rows if r.replaced_at)
    assert replaced.token_hash == auth.sha(old)
    assert replaced.expires_at <= datetime.now(timezone.utc) + timedelta(seconds=auth.ROTATION_GRACE_SECONDS + 1)
    # The CSRF token carries over, so open pages keep working.
    assert client.post("/api/security/sessions/revoke-all", json={}, headers={"X-CSRF-Token": csrf}).status_code == 200
    # After the grace period the old token is dead.
    with db.session() as s:
        s.execute(update(UserSession).where(UserSession.token_hash == auth.sha(old))
                  .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        s.commit()
    client.cookies.set("pc_session", old)
    assert client.get("/api/me").status_code == 401


def test_logout_ends_the_whole_session_family(client, make_user):
    email = make_user("citizen")
    csrf = login(client, email)
    _age(email, created_at=datetime.now(timezone.utc) - timedelta(hours=1))
    client.get("/api/me")                                   # rotate: two rows in the family
    assert len(_rows(email)) == 2
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert not _rows(email)


def test_oldest_sessions_end_beyond_the_cap(make_user, database):
    email = make_user("citizen")
    cap = get_settings().max_sessions_per_user
    clients = []
    for _ in range(cap + 1):
        c = TestClient(create_app())
        login(c, email)
        clients.append(c)
    assert len({r.family_id for r in _rows(email)}) == cap
    assert clients[0].get("/api/me").status_code == 401 and clients[-1].get("/api/me").status_code == 200


def test_browser_change_mid_session_is_flagged(client, make_user):
    email = make_user("citizen")
    login(client, email)
    r = client.get("/api/me", headers={"User-Agent": "curl/8.0 (stolen cookie)"})
    assert r.status_code == 200
    rows = _rows(email)
    assert "user_agent_changed" in rows[0].suspicious
    with db.session() as s:
        ev = s.scalar(select(AuditEntry).where(AuditEntry.action == "session_suspicious",
                                               AuditEntry.user_id == _uid(email)))
    assert ev and ev.details["severity"] == "high"
    client.get("/api/me", headers={"User-Agent": "curl/8.0 (stolen cookie)"})    # recorded once, not per request
    with db.session() as s:
        assert len(s.scalars(select(AuditEntry).where(AuditEntry.action == "session_suspicious",
                                                      AuditEntry.user_id == _uid(email))).all()) == 1


def test_sign_in_from_a_new_address_is_noted(client, make_user):
    email = make_user("citizen")
    with db.session() as s:   # a previous sign-in from elsewhere
        u = s.scalar(select(User).where(User.email == email))
        s.add(AuditEntry(user_id=u.id, role=u.role, purpose="auth", action="login", client_ip="198.51.100.7"))
        s.commit()
    login(client, email)
    sessions = client.get("/api/security/me").json()["sessions"]
    assert sessions[0]["suspicious"] == ["new_ip"]
    with db.session() as s:
        last = s.scalars(select(AuditEntry).where(AuditEntry.action == "login", AuditEntry.user_id == u.id)
                         .order_by(AuditEntry.id.desc())).first()
    assert last.details.get("new_ip") is True


def test_sign_in_history_shows_failed_attempts_on_my_account(client, make_user):
    email = make_user("citizen")
    client.cookies.clear()
    client.post("/api/auth/login", json={"email": email, "password": "wrong password here"})
    login(client, email)
    history = client.get("/api/security/me").json()["history"]
    actions = [h["action"] for h in history]
    assert "login_failed" in actions and "login" in actions
    assert all(h.get("details", {}).get("password") is None for h in history)


def test_cookie_uses_the_host_prefix_over_https(monkeypatch):
    monkeypatch.setattr(get_settings(), "cookie_secure", True)
    assert auth.cookie_name() == "__Host-pc_session"
    monkeypatch.setattr(get_settings(), "cookie_secure", False)
    assert auth.cookie_name() == "pc_session"


def test_session_rows_record_device_and_address(client, make_user):
    email = make_user("bank")
    login(client, email)
    row = _rows(email)[0]
    assert row.ip == "testclient" and row.user_agent == "testclient" and row.auth_method == "password"
    assert audit.client_ip(None) == ""
    assert PASSWORD not in (row.user_agent + row.ip)
