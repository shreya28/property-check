"""
Milestone 3: privacy request workflows, documents, erasure, retention (redaction, deletion,
archival, legal holds), policy versions, incidents, access review and audit integrity.
"""
import base64
import copy
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from property_check import db, governance, retention
from property_check.api import create_app
from property_check.models import (AuditEntry, GovernancePolicy, PrivacyRequest, SourceRecord, UploadedDocument,
                                   User, UserSession)

from .conftest import login

PDF = b"%PDF-1.4\n% synthetic test document\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def two(database, make_user):
    """(requester client, csrf, email) and (admin client, csrf)."""
    with TestClient(create_app()) as rc, TestClient(create_app()) as ac:
        email = make_user("citizen")
        rcsrf = login(rc, email)
        acsrf = login(ac, make_user("admin"))
        yield (rc, rcsrf, email), (ac, acsrf)


def post(client, csrf, path, body=None):
    return client.post(path, json=body, headers={"X-CSRF-Token": csrf})


def new_request(client, csrf, **kw):
    body = {"kind": "access", "subject": "Copy of my data", "description": "Synthetic test request.", **kw}
    r = post(client, csrf, "/api/privacy/requests", body)
    assert r.status_code == 201, r.text
    return r.json()["ref"]


def source_fingerprint():
    with db.session() as s:
        rows = s.execute(select(SourceRecord.id, SourceRecord.content_hash, SourceRecord.is_latest)
                         .order_by(SourceRecord.id)).all()
    return hashlib.sha256(json.dumps([list(map(str, r)) for r in rows]).encode()).hexdigest()


def actions_for(query):
    with db.session() as s:
        return [a for a in s.scalars(select(AuditEntry.action).where(AuditEntry.query == query)
                                      .order_by(AuditEntry.id))]


def old_entry(user_email, action, days, query="Synthetic Person Name", **kw):
    """Insert an audit entry dated `days` ago (inserting is allowed; changing is not)."""
    with db.session() as s:
        u = s.scalar(select(User).where(User.email == user_email))
        a = AuditEntry(user_id=u.id, role=u.role, purpose=kw.get("purpose", "legal"), action=action, query=query,
                       outcome="1 result(s)", client_ip="203.0.113.9", organisation_id=u.organisation_id,
                       details={"input_type": "name", "reference": "CASE-1", "policy_version": 1},
                       at=datetime.now(timezone.utc) - timedelta(days=days))
        s.add(a)
        s.commit()
        return a.id


def entry(aid):
    with db.session() as s:
        return s.get(AuditEntry, aid)


@pytest.fixture
def policy_restore(database):
    yield
    with db.session() as s:
        governance.activate(s, governance.load_file(), "restore after test")
        s.commit()


def set_policy(change):
    with db.session() as s:
        data = copy.deepcopy(governance.active(s)[1].policy)
        change(data)
        governance.activate(s, governance.Policy.from_dict(data), "test policy change")
        s.commit()


# ---------------------------------------------------------------- privacy requests
def test_request_lifecycle_with_status_tracking(two):
    (rc, rcsrf, _), (ac, acsrf) = two
    ref = new_request(rc, rcsrf)
    assert ref.startswith("PR-")
    mine = rc.get(f"/api/privacy/requests/{ref}").json()
    assert mine["status"] == "submitted" and mine["due_at"] and not mine["overdue"] and "requester" not in mine
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/status", {"status": "awaiting_requester",
                                                                       "note": "Which account email?"})
    assert r.json()["status"] == "awaiting_requester"
    assert post(rc, rcsrf, f"/api/privacy/requests/{ref}/reply", {"note": "This one."}).json()["status"] == "in_progress"
    post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/note", {"note": "checked identity", "internal": True})
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/status", {"status": "resolved", "note": "Sent."})
    assert r.status_code == 400   # an outcome is required to close
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/status",
             {"status": "resolved", "note": "Summary sent.", "outcome_code": "data_provided"})
    assert r.status_code == 200 and r.json()["closed_at"]
    seen = rc.get(f"/api/privacy/requests/{ref}").json()
    assert [e["kind"] for e in seen["events"]] == ["created", "status", "reply", "status"]   # internal note hidden
    assert all(not e["internal"] for e in seen["events"])
    assert post(rc, rcsrf, f"/api/privacy/requests/{ref}/reply", {"note": "more"}).status_code == 409
    assert actions_for(ref)[:1] == ["privacy_request_created"] and "privacy_request_status" in actions_for(ref)


def test_invalid_transitions_and_outcomes_are_refused(two):
    (rc, rcsrf, _), (ac, acsrf) = two
    ref = new_request(rc, rcsrf, kind="grievance")
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/status",
             {"status": "resolved", "note": "x", "outcome_code": "account_erased"})
    assert r.status_code == 400
    post(rc, rcsrf, f"/api/privacy/requests/{ref}/withdraw")
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/status", {"status": "in_progress", "note": "x"})
    assert r.status_code == 409


def test_correction_of_a_registry_record_is_referred_not_applied(two):
    (rc, rcsrf, _), (ac, acsrf) = two
    before = source_fingerprint()
    ref = new_request(rc, rcsrf, kind="correction", subject="Wrong owner name", source="DORIS",
                      source_ref="2019/SR-VI/1/1234", description="The deed spells my name wrongly (synthetic).")
    created = rc.get(f"/api/privacy/requests/{ref}").json()
    assert "cannot change official records" in created["events"][0]["note"] and created["referral"]
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/status",
             {"status": "resolved", "note": "Referred to the Sub-Registrar.", "outcome_code": "referred_to_source"})
    assert r.json()["outcome_code"] == "referred_to_source"
    assert source_fingerprint() == before


def test_account_name_correction(two):
    (rc, rcsrf, email), (ac, acsrf) = two
    ref = new_request(rc, rcsrf, kind="correction", subject="Name spelt wrong", description="Use Test Citizen-Two.")
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/correct-name",
             {"display_name": "Test Citizen-Two", "note": "Corrected as asked."})
    assert r.json()["status"] == "resolved" and r.json()["outcome_code"] == "corrected_account"
    assert rc.get("/api/me").json()["user"]["name"] == "Test Citizen-Two"


def test_request_limits_and_validation(two):
    (rc, rcsrf, _), _ = two
    assert post(rc, rcsrf, "/api/privacy/requests", {"kind": "delete_everything", "subject": "x",
                                                     "description": "x"}).status_code == 422
    assert post(rc, rcsrf, "/api/privacy/requests", {"kind": "access", "subject": "   ",
                                                     "description": "x"}).status_code == 400
    assert post(rc, rcsrf, "/api/privacy/requests", {"kind": "access", "subject": "x", "description": "x",
                                                     "property_id": "../1"}).status_code == 400
    for _ in range(10):
        new_request(rc, rcsrf)
    assert post(rc, rcsrf, "/api/privacy/requests", {"kind": "access", "subject": "x",
                                                     "description": "x"}).status_code == 429


# ---------------------------------------------------------------- documents
def test_documents_are_type_checked_size_limited_and_private(two, make_user):
    (rc, rcsrf, _), (ac, acsrf) = two
    ref = new_request(rc, rcsrf, kind="correction", subject="Evidence", description="See attached (synthetic).")
    up = lambda data, name="evidence.pdf": post(rc, rcsrf, f"/api/privacy/requests/{ref}/documents",
                                               {"filename": name, "content_base64": base64.b64encode(data).decode()})
    assert up(b"MZ\x90\x00 not a pdf", "evil.pdf").status_code == 415    # decided by content, not the name
    assert up(b"%PDF" + b"x" * (5 * 1024 * 1024)).status_code == 413
    r = up(PDF, "../../etc/pass wd.pdf")
    assert r.status_code == 201 and "/" not in r.json()["filename"] and r.json()["type"] == "application/pdf"
    doc_id = r.json()["id"]
    assert up(PNG, "photo.png").json()["type"] == "image/png"
    got = rc.get(f"/api/privacy/requests/{ref}/documents/{doc_id}")
    assert got.content == PDF and got.headers["content-disposition"].startswith("attachment")
    assert ac.get(f"/api/privacy/requests/{ref}/documents/{doc_id}").status_code == 200
    with TestClient(create_app()) as other:
        login(other, make_user("citizen"))
        assert other.get(f"/api/privacy/requests/{ref}/documents/{doc_id}").status_code == 404
    assert "privacy_document_downloaded" in actions_for(ref)
    with db.session() as s, pytest.raises(DBAPIError, match="uploaded_documents"):
        s.execute(text("DELETE FROM uploaded_documents WHERE id = :i"), {"i": doc_id})
    with db.session() as s, pytest.raises(DBAPIError, match="uploaded_documents"):
        s.execute(text("UPDATE uploaded_documents SET filename = 'x' WHERE id = :i"), {"i": doc_id})


# ---------------------------------------------------------------- erasure
def test_erasure_pseudonymises_the_account_and_redacts_its_activity(two):
    (rc, rcsrf, email), (ac, acsrf) = two
    rc.get("/api/search", params={"q": "Mundka 23//4", "purpose": "purchase"})
    with db.session() as s:
        uid = s.scalar(select(User.id).where(User.email == email))
        n_entries = s.scalar(select(func.count()).select_from(AuditEntry).where(AuditEntry.user_id == uid))
    before = source_fingerprint()
    ref = new_request(rc, rcsrf, kind="erasure", subject="Delete my account", description="Synthetic.")
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/erase", {"note": "Identity confirmed."})
    assert r.status_code == 200 and r.json()["outcome_code"] == "account_erased" and r.json()["redacted"] >= 2
    with db.session() as s:
        u = s.get(User, uid)
        assert not u.is_active and u.erased_at and u.email.endswith("@erased.invalid") and u.display_name == "Erased user"
        assert s.scalar(select(func.count()).select_from(UserSession).where(UserSession.user_id == uid)) == 0
        entries = s.scalars(select(AuditEntry).where(AuditEntry.user_id == uid)).all()
        assert len(entries) >= n_entries        # nothing removed from the audit trail
        searches = [a for a in entries if a.action == "search"]
        assert searches and all(a.query == "[redacted]" and a.client_ip == "" and a.redacted_at for a in searches)
        assert all(a.purpose == "purchase" and a.role == "citizen" for a in searches)
        assert s.scalar(select(PrivacyRequest.status).where(PrivacyRequest.ref == ref)) == "resolved"
    assert rc.get("/api/me").status_code == 401          # signed out everywhere
    assert source_fingerprint() == before
    assert "privacy_account_erased" in actions_for(ref)


def test_erasure_is_blocked_by_a_legal_hold(two):
    (rc, rcsrf, email), (ac, acsrf) = two
    ref = new_request(rc, rcsrf, kind="erasure", subject="Delete me", description="Synthetic.")
    hold = post(ac, acsrf, "/api/admin/privacy/holds", {"reason": "Court order (synthetic)", "user_email": email})
    assert hold.status_code == 201
    r = post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/erase", {"note": "try"})
    assert r.status_code == 409 and "legal hold" in r.json()["detail"]
    assert "privacy_erasure_blocked" in actions_for(ref)
    with db.session() as s:
        assert s.scalar(select(User.is_active).where(User.email == email))
    post(ac, acsrf, f"/api/admin/privacy/holds/{hold.json()['id']}/release", {"note": "order lifted"})
    assert post(ac, acsrf, f"/api/admin/privacy/requests/{ref}/erase", {"note": "now"}).status_code == 200


def test_admin_accounts_and_other_request_kinds_cannot_be_erased(make_user):
    with TestClient(create_app()) as a1, TestClient(create_app()) as a2:
        c1, c2 = login(a1, make_user("admin")), login(a2, make_user("admin"))
        ref = new_request(a1, c1, kind="erasure", subject="Erase me", description="x")
        assert post(a2, c2, f"/api/admin/privacy/requests/{ref}/erase", {"note": "x"}).status_code == 409
        ref2 = new_request(a1, c1, kind="access", subject="x", description="x")
        assert post(a2, c2, f"/api/admin/privacy/requests/{ref2}/erase", {"note": "x"}).status_code == 409


# ---------------------------------------------------------------- retention
def test_retention_preview_changes_nothing_and_run_needs_confirmation(two):
    (rc, rcsrf, email), (ac, acsrf) = two
    aid = old_entry(email, "search", 400)
    r = post(ac, acsrf, "/api/admin/privacy/retention/preview")
    assert r.status_code == 200 and r.json()["mode"] == "preview"
    assert r.json()["results"]["search_history"]["eligible"] >= 1
    assert entry(aid).query == "Synthetic Person Name"
    assert post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "x"}).status_code == 400
    assert post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": " ", "confirm": True}).status_code in (409, 422)


def test_retention_redacts_old_personal_content_but_keeps_the_record(two):
    (rc, rcsrf, email), (ac, acsrf) = two
    old_search = old_entry(email, "search", 400)
    old_login = old_entry(email, "login_failed", 200, query=email)
    recent = old_entry(email, "search", 10)
    old_admin = old_entry(email, "privacy_request_created", 4000, query="PR-000000")
    young_login = old_entry(email, "login", 100)
    before = source_fingerprint()
    r = post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "monthly run (test)", "confirm": True})
    assert r.status_code == 200, r.text
    res = r.json()["results"]
    assert res["search_history"]["done"] >= 1 and res["auth_events"]["done"] >= 1
    a = entry(old_search)
    assert (a.query, a.outcome, a.client_ip) == ("[redacted]", "[redacted]", "") and a.redacted_at
    assert (a.action, a.purpose, a.role) == ("search", "legal", "citizen") and a.user_id
    assert "reference" not in a.details and a.details["input_type"] == "name"
    assert entry(old_login).query == "[redacted]"
    assert entry(recent).query == "Synthetic Person Name"          # inside the period
    assert entry(young_login).query == "Synthetic Person Name"     # auth period is 180 days
    assert entry(old_admin).query == "PR-000000"                   # admin trail is never redacted
    assert source_fingerprint() == before                          # official records untouched
    assert res["source_records"]["action"] == "retain" and "done" in res["source_records"]
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditEntry).where(
            AuditEntry.action == "retention_executed", AuditEntry.details["run_id"].astext == str(r.json()["id"]))) == 1


def test_legal_holds_stop_retention(two, make_user):
    (rc, rcsrf, email), (ac, acsrf) = two
    aid = old_entry(email, "view_report", 500, query="P-000001")
    other = old_entry(make_user("citizen"), "view_report", 500, query="P-000002")   # not held: must go
    hold = post(ac, acsrf, "/api/admin/privacy/holds", {"reason": "Investigation (synthetic)", "user_email": email}).json()
    r = post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "run with hold", "confirm": True}).json()
    assert r["results"]["report_access"]["held_back"] >= 1 and r["results"]["report_access"]["done"] >= 1
    assert entry(aid).query == "P-000001" and entry(other).query == "[redacted]"
    post(ac, acsrf, f"/api/admin/privacy/holds/{hold['id']}/release", {"note": "closed"})
    cat = post(ac, acsrf, "/api/admin/privacy/holds", {"reason": "Regulator inquiry", "category": "report_access"}).json()
    r = post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "category hold", "confirm": True}).json()
    assert r["results"]["report_access"].get("done", 0) == 0 and entry(aid).query == "P-000001"
    post(ac, acsrf, f"/api/admin/privacy/holds/{cat['id']}/release", {"note": "inquiry closed"})
    post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "after holds", "confirm": True})
    assert entry(aid).query == "[redacted]"


def test_retention_deletes_documents_of_long_closed_requests(two):
    (rc, rcsrf, _), (ac, acsrf) = two
    ref = new_request(rc, rcsrf, kind="correction", subject="Evidence", description="Synthetic.")
    post(rc, rcsrf, f"/api/privacy/requests/{ref}/documents",
         {"filename": "a.pdf", "content_base64": base64.b64encode(PDF).decode()})
    recent_ref = new_request(rc, rcsrf, kind="correction", subject="Evidence 2", description="Synthetic.")
    post(rc, rcsrf, f"/api/privacy/requests/{recent_ref}/documents",
         {"filename": "b.pdf", "content_base64": base64.b64encode(PDF).decode()})
    for r_ in (ref, recent_ref):
        post(rc, rcsrf, f"/api/privacy/requests/{r_}/withdraw")
    with db.session() as s:
        s.execute(text("UPDATE privacy_requests SET closed_at = now() - interval '400 days' WHERE ref = :r"), {"r": ref})
        s.commit()
    post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "documents", "confirm": True})
    docs = lambda r_: rc.get(f"/api/privacy/requests/{r_}").json()["documents"]
    assert docs(ref) == [] and len(docs(recent_ref)) == 1
    assert rc.get(f"/api/privacy/requests/{ref}").json()["status"] == "withdrawn"   # the request itself stays


def test_archive_then_redact_writes_an_encrypted_archive(two, tmp_path, monkeypatch, policy_restore):
    from cryptography.fernet import Fernet
    (rc, rcsrf, email), (ac, acsrf) = two
    set_policy(lambda d: d["retention"]["auth_events"].update(action="archive_redact"))
    marker = f"archive-{uuid.uuid4().hex[:6]}@example.test"
    aid = old_entry(email, "login_failed", 300, query=marker)
    monkeypatch.delenv("PC_ARCHIVE_KEY", raising=False)
    r = post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "no key", "confirm": True})
    assert r.status_code == 409 and "PC_ARCHIVE_KEY" in r.json()["detail"]
    assert entry(aid).query == marker                               # nothing changed
    monkeypatch.setenv("PC_ARCHIVE_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("PC_ARCHIVE_DIR", str(tmp_path))
    r = post(ac, acsrf, "/api/admin/privacy/retention/run", {"note": "archive run", "confirm": True})
    assert r.status_code == 200, r.text
    arc = r.json()["results"]["auth_events"]["archive"]
    path = tmp_path / arc["file"]
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert marker.encode() not in path.read_bytes()                 # encrypted at rest
    assert hashlib.sha256(path.read_bytes()).hexdigest() == arc["sha256"]
    assert marker in {rec["query"] for rec in retention.read_archive(path)}
    assert entry(aid).query == "[redacted]"


def test_retention_policy_rejects_unsafe_rules(database):
    with db.session() as s:
        base = governance.active(s)[1].policy
    for key, rule, match in (("source_records", {"days": 365, "action": "redact"}, "not allowed"),
                             ("review_decisions", {"days": 365, "action": "delete"}, "not allowed"),
                             ("admin_audit", {"days": 365, "action": "redact"}, "not allowed"),
                             ("search_history", {"days": 5, "action": "redact"}, "at least"),
                             ("search_history", {"days": 365, "action": "delete"}, "not allowed")):
        data = copy.deepcopy(base)
        data["retention"][key] = rule
        with pytest.raises(governance.PolicyError, match=match):
            governance.Policy.from_dict(data)
    data = copy.deepcopy(base)
    del data["retention"]["auth_events"]
    with pytest.raises(governance.PolicyError, match="missing"):
        governance.Policy.from_dict(data)


# ---------------------------------------------------------------- the audit trail
@pytest.mark.parametrize("sql", [
    "UPDATE audit_log SET query = '[redacted]', outcome = '[redacted]', client_ip = '', redacted_at = now() "
    "WHERE id = :i",                                                              # no declared run
])
def test_redaction_outside_a_run_is_refused(two, sql):
    (_, _, email), _ = two
    aid = old_entry(email, "search", 400)
    with db.session() as s, pytest.raises(DBAPIError, match="append-only"):
        s.execute(text(sql), {"i": aid})


@pytest.mark.parametrize("action,sql", [
    ("privacy_request_created", "query = '[redacted]', outcome = '[redacted]', client_ip = '', redacted_at = now()"),
    ("search", "query = '[redacted]', outcome = '[redacted]', client_ip = '', redacted_at = now(), role = 'admin'"),
    ("search", "query = 'changed', outcome = '[redacted]', client_ip = '', redacted_at = now()"),
    ("search", "query = '[redacted]', outcome = '[redacted]', client_ip = '', redacted_at = now(), "
               "details = '{\"injected\": true}'::jsonb"),
])
def test_even_a_declared_run_can_only_blank_personal_content(two, action, sql):
    (_, _, email), _ = two
    aid = old_entry(email, action, 400)
    with db.session() as s:
        s.execute(text("SELECT set_config('pc.redaction', 'retention:1', true)"))
        with pytest.raises(DBAPIError, match="append-only"):
            s.execute(text(f"UPDATE audit_log SET {sql} WHERE id = :i"), {"i": aid})


def test_redacted_entries_cannot_be_changed_again(two):
    (_, _, email), _ = two
    aid = old_entry(email, "search", 400)
    with db.session() as s:
        s.execute(text("SELECT set_config('pc.redaction', 'retention:1', true)"))
        s.execute(text("UPDATE audit_log SET query = '[redacted]', outcome = '[redacted]', client_ip = '', "
                       "redacted_at = now() WHERE id = :i"), {"i": aid})
        s.commit()
    with db.session() as s:
        s.execute(text("SELECT set_config('pc.redaction', 'retention:1', true)"))
        with pytest.raises(DBAPIError, match="append-only"):
            s.execute(text("UPDATE audit_log SET redacted_at = now() WHERE id = :i"), {"i": aid})


@pytest.fixture
def governance_rows(two):
    """Make sure every governance table has a row, so row-level triggers have something to guard."""
    (rc, rcsrf, _), (ac, acsrf) = two
    new_request(rc, rcsrf)
    post(ac, acsrf, "/api/admin/privacy/incidents", {"title": "Drill (synthetic)", "description": "x", "severity": "low"})
    post(ac, acsrf, "/api/admin/privacy/access-review", {"days": 1, "note": "drill"})
    post(ac, acsrf, "/api/admin/privacy/retention/preview")
    post(ac, acsrf, "/api/admin/privacy/holds", {"reason": "drill", "category": "privacy_incidents"})


@pytest.mark.parametrize("table", ["notice_acknowledgements", "privacy_request_events", "privacy_incident_events",
                                   "access_reviews"])
@pytest.mark.parametrize("verb", ["UPDATE {t} SET id = id", "DELETE FROM {t}", "TRUNCATE {t} CASCADE"])
def test_governance_histories_are_append_only(governance_rows, table, verb):
    with db.session() as s, pytest.raises(DBAPIError, match="append-only"):
        s.execute(text(verb.format(t=table)))


@pytest.mark.parametrize("table", ["privacy_requests", "privacy_incidents", "retention_runs", "legal_holds"])
def test_case_records_are_never_deleted(governance_rows, table):
    with db.session() as s, pytest.raises(DBAPIError, match="append-only"):
        s.execute(text(f"DELETE FROM {table}"))


def test_audit_access_is_itself_audited(signed_in):
    client, _ = signed_in("admin")
    me = client.get("/api/me").json()["user"]["email"]
    client.get("/api/audit", params={"action": "search"})
    client.get("/api/admin/privacy/access-review", params={"days": 7})
    with db.session() as s:
        rows = s.execute(select(AuditEntry.action, AuditEntry.query).join(User, User.id == AuditEntry.user_id)
                         .where(User.email == me)).all()
    assert ("audit_viewed", "action=search") in rows
    assert ("access_review_viewed", "last 7 days") in rows


def test_admin_reading_a_request_is_audited(two):
    (rc, rcsrf, _), (ac, _) = two
    ref = new_request(rc, rcsrf)
    rc.get(f"/api/privacy/requests/{ref}")                # the requester's own view isn't logged
    assert "privacy_request_viewed" not in actions_for(ref)
    detail = ac.get(f"/api/privacy/requests/{ref}").json()
    assert detail["requester"]["role"] == "citizen" and "allowed_outcomes" in detail
    assert "privacy_request_viewed" in actions_for(ref)


# ---------------------------------------------------------------- policy versions
def test_policy_changes_are_versioned_audited_and_immutable(signed_in, policy_restore):
    client, csrf = signed_in("admin")
    cur = client.get("/api/admin/privacy/policy").json()
    data = copy.deepcopy(cur["active"]["policy"])
    data["retention"]["search_history"]["days"] = 730
    r = client.post("/api/admin/privacy/policy", json={"policy": data, "note": "Counsel advised two years"},
                    headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and r.json()["version"] == cur["active"]["version"] + 1
    assert any("search_history.days: 365 -> 730" in c for c in r.json()["changes"])
    bad = copy.deepcopy(data)
    bad["retention"]["source_records"]["action"] = "delete"
    r = client.post("/api/admin/privacy/policy", json={"policy": bad, "note": "x"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 400 and "Official government records" in r.json()["detail"]
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(GovernancePolicy).where(GovernancePolicy.is_active)) == 1
        entry_ = s.scalars(select(AuditEntry).where(AuditEntry.action == "privacy_policy_activated")
                           .order_by(AuditEntry.id.desc())).first()
        assert "Counsel advised" in entry_.outcome
        with pytest.raises(DBAPIError, match="governance_policies"):
            s.execute(text("UPDATE governance_policies SET policy = '{}'::jsonb"))
        s.rollback()
        with pytest.raises(DBAPIError, match="governance_policies"):
            s.execute(text("DELETE FROM governance_policies"))


def test_editing_the_policy_file_does_not_change_the_live_policy(database, tmp_path, monkeypatch):
    with db.session() as s:
        before = governance.active(s)[1].version
    src = governance.resolve_path().read_text().replace("daily_limit = 50", "daily_limit = 1")
    (tmp_path / "privacy.toml").write_text(src)
    monkeypatch.setenv("PC_PRIVACY_CONFIG", str(tmp_path / "privacy.toml"))
    with db.session() as s:
        policy, row = governance.active(s)
        assert row.version == before and policy.name_search_daily_limit == 50
        assert governance.diff(policy, governance.load_file()) == ["name_search.daily_limit: 50 -> 1"]


def test_shipped_policy_file_is_valid_and_marks_legal_review(database):
    pol = governance.load_file()
    assert set(pol.purposes) >= {"purchase", "loan", "legal", "verification", "support"}
    assert "LEGAL REVIEW" in governance.resolve_path().read_text()
    assert all(r.action == "retain" for k, r in pol.retention.items()
               if k in ("source_records", "review_decisions", "admin_audit"))


# ---------------------------------------------------------------- incidents
def test_incident_tracking(two):
    _, (ac, acsrf) = two
    detected = (datetime.now(timezone.utc) - timedelta(hours=100)).isoformat()
    r = post(ac, acsrf, "/api/admin/privacy/incidents",
             {"title": "Report emailed to wrong bank (synthetic)", "description": "Drill.", "severity": "high",
              "detected_at": detected, "categories": ["report_access"], "affected_estimate": 1})
    assert r.status_code == 201
    inc = r.json()
    assert inc["ref"].startswith("PI-") and inc["report_overdue"]    # 100 h > 72 h, Board not yet told
    upd = lambda body: post(ac, acsrf, f"/api/admin/privacy/incidents/{inc['ref']}/update", body)
    assert upd({"note": "Recalled the email", "status": "contained"}).json()["status"] == "contained"
    assert upd({"note": "go back", "status": "open"}).status_code == 409
    r = upd({"note": "Filed with the Board (drill)", "board_notified": True})
    assert r.json()["board_notified_at"] and not r.json()["report_overdue"]
    upd({"note": "Done", "status": "closed"})
    assert upd({"note": "late"}).status_code == 409
    assert post(ac, acsrf, "/api/admin/privacy/incidents", {"title": "x", "description": "x", "severity": "low",
                                                            "categories": ["nonsense"]}).status_code == 400
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert post(ac, acsrf, "/api/admin/privacy/incidents", {"title": "x", "description": "x", "severity": "low",
                                                            "detected_at": future}).status_code == 400
    assert actions_for(inc["ref"]).count("privacy_incident_updated") == 3


# ---------------------------------------------------------------- access review and dashboard
def test_access_review_flags_and_sign_off(two, make_user):
    (rc, rcsrf, email), (ac, acsrf) = two
    for _ in range(5):
        rc.get("/api/search", params={"q": "Bawana 45//12", "purpose": "loan"})   # refused: citizen
    review = ac.get("/api/admin/privacy/access-review", params={"days": 1}).json()
    me = next(u for u in review["users"] if u["email"] == email)
    assert me["denied"] >= 5 and any("refused" in f for f in me["flags"])
    assert me["denial_codes"].get("purpose_not_allowed_for_role", 0) >= 5
    r = post(ac, acsrf, "/api/admin/privacy/access-review", {"days": 1, "note": "Reviewed; spoke to user (test)."})
    assert r.status_code == 201 and email in r.json()["findings"]["flags"]
    assert ac.get("/api/admin/privacy/access-review").json()["last_review"]["note"].startswith("Reviewed")


def test_dashboard_overview_lists_every_data_category(signed_in):
    client, _ = signed_in("admin")
    o = client.get("/api/admin/privacy/overview").json()
    keys = {c["key"] for c in o["inventory"]}
    assert keys == set(governance.CATEGORIES)
    src = next(c for c in o["inventory"] if c["key"] == "source_records")
    assert src["records"] > 0 and src["allowed_actions"] == ["retain"] and src["classification"] == "personal_third_party"
    assert o["activities"] and o["policy"]["version"] >= 1 and set(o["cases"]) >= {"requests_open", "incidents_open"}
