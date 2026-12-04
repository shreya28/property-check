"""
Milestone 3: purpose limitation, the privacy notice, personal-data search restrictions,
role and organisation checks, and isolation between users and organisations.
"""
import copy

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from property_check import db, governance
from property_check.api import create_app
from property_check.models import AuditEntry, Organisation, User

from .conftest import login, org_id

KHASRA = "Bawana 45//12"
NAME = "Meera Joshi"


@pytest.fixture
def other_client(database):
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def with_policy(database):
    """Activate a modified policy for one test, then restore the file's policy."""
    def _apply(change) -> None:
        with db.session() as s:
            data = copy.deepcopy(governance.active(s)[1].policy)
            change(data)
            governance.activate(s, governance.Policy.from_dict(data), "test policy change")
            s.commit()
    yield _apply
    with db.session() as s:
        governance.activate(s, governance.load_file(), "restore after test")
        s.commit()


def search(client, q=KHASRA, purpose="purchase", ref=""):
    return client.get("/api/search", params={"q": q, "purpose": purpose, "ref": ref})


def last_audit(email, action=None):
    with db.session() as s:
        q = (select(AuditEntry).join(User, User.id == AuditEntry.user_id).where(User.email == email)
             .order_by(AuditEntry.id.desc()))
        if action:
            q = q.where(AuditEntry.action == action)
        return s.scalars(q.limit(1)).first()


# ---------------------------------------------------------------- purposes
@pytest.mark.parametrize("purpose", ["", "made_up", "PURCHASE", "x" * 32])
def test_every_search_needs_an_approved_purpose(signed_in, purpose):
    client, _ = signed_in("citizen")
    r = search(client, purpose=purpose)
    assert r.status_code == 400 and r.headers["x-denial-code"] == "purpose_missing"


@pytest.mark.parametrize("role,purpose", [("citizen", "loan"), ("citizen", "verification"), ("bank", "verification"),
                                          ("official", "purchase"), ("official", "loan"), ("admin", "legal")])
def test_purposes_are_limited_by_role(signed_in, role, purpose):
    client, _ = signed_in(role)
    r = search(client, purpose=purpose)
    assert r.status_code == 403 and r.headers["x-denial-code"] == "purpose_not_allowed_for_role"


def test_refused_searches_are_audited_with_their_reason(signed_in, make_user, client):
    email = make_user("citizen")
    login(client, email)
    assert search(client, purpose="loan").status_code == 403
    a = last_audit(email)
    assert a.action == "search_denied" and a.purpose == "loan" and a.query == KHASRA
    assert a.details["code"] == "purpose_not_allowed_for_role" and a.details["policy_version"] >= 1


def test_report_views_need_a_purpose_too(signed_in, make_user, client):
    email = make_user("citizen")
    login(client, email)
    pid = search(client).json()["results"][0]["pid"]
    r = client.get(f"/api/property/{pid}")
    assert r.status_code == 400
    assert last_audit(email).action == "report_denied"
    assert client.get(f"/api/property/{pid}", params={"purpose": "loan"}).status_code == 403
    assert client.get(f"/api/property/{pid}", params={"purpose": "purchase"}).status_code == 200


def test_bank_purpose_needs_a_bank_organisation(make_user, client):
    email = make_user("bank", org=("Test Law Chambers (synthetic)", "law_firm"))
    login(client, email)
    r = search(client, purpose="loan")
    assert r.status_code == 403 and r.headers["x-denial-code"] == "purpose_not_allowed_for_organisation"
    assert search(client, purpose="legal").status_code == 200   # a law firm may still do legal verification


def test_purpose_list_shown_to_each_user_is_what_they_may_use(signed_in):
    for role, expected in (("citizen", {"purchase", "legal"}), ("bank", {"purchase", "loan", "legal"}),
                           ("official", {"legal", "verification"}), ("admin", {"support"})):
        client, _ = signed_in(role)
        assert set(client.get("/api/meta").json()["purposes"]) == expected, role


def test_references_are_validated_and_logged(make_user, client):
    email = make_user("bank")
    login(client, email)
    r = search(client, purpose="loan", ref="<script>")
    assert r.status_code == 400 and r.headers["x-denial-code"] == "reference_invalid"
    assert search(client, purpose="loan", ref="LN/2026/00042").status_code == 200
    assert last_audit(email, "search").details["reference"] == "LN/2026/00042"


def test_a_purpose_that_requires_a_reference_refuses_without_one(signed_in, with_policy):
    with_policy(lambda d: d["purposes"]["loan"].update(requires_reference=True))
    client, _ = signed_in("bank")
    r = search(client, purpose="loan")
    assert r.status_code == 400 and r.headers["x-denial-code"] == "reference_required"
    assert search(client, purpose="loan", ref="LN-1").status_code == 200


def test_disabling_a_purpose_takes_effect_immediately(signed_in, with_policy):
    client, _ = signed_in("citizen")
    assert search(client, purpose="legal").status_code == 200
    with_policy(lambda d: d["purposes"]["legal"].update(enabled=False))
    assert search(client, purpose="legal").status_code == 400
    assert "legal" not in client.get("/api/meta").json()["purposes"]


# ---------------------------------------------------------------- the privacy notice
def test_searching_waits_for_the_notice_to_be_acknowledged(make_user, client):
    email = make_user("citizen")
    csrf = login(client, email, acknowledge=False)
    assert client.get("/api/me").json()["notice"]["required"] is True
    r = search(client)
    assert r.status_code == 428 and r.headers["x-denial-code"] == "notice_required"
    notice = client.get("/api/privacy/notice").json()
    assert notice["text"] and notice["retention"]
    stale = client.post("/api/privacy/notice/acknowledge", json={"version": "old"}, headers={"X-CSRF-Token": csrf})
    assert stale.status_code == 409
    assert client.post("/api/privacy/notice/acknowledge", json={"version": notice["version"]}).status_code == 403
    assert client.post("/api/privacy/notice/acknowledge", json={"version": notice["version"]},
                       headers={"X-CSRF-Token": csrf}).status_code == 200
    assert search(client).status_code == 200
    assert last_audit(email, "notice_acknowledged").query == notice["version"]


def test_a_new_notice_version_must_be_acknowledged_again(signed_in, with_policy):
    client, csrf = signed_in("citizen")
    assert search(client).status_code == 200
    with_policy(lambda d: d["policy"].update(notice_version="2026-12-draft-2", notice_text="Changed notice."))
    assert search(client).status_code == 428
    client.post("/api/privacy/notice/acknowledge", json={"version": "2026-12-draft-2"}, headers={"X-CSRF-Token": csrf})
    assert search(client).status_code == 200


# ---------------------------------------------------------------- searching for people
def test_citizens_cannot_search_by_a_persons_name(signed_in):
    client, _ = signed_in("citizen")
    for purpose in ("purchase", "legal"):
        r = search(client, q=NAME, purpose=purpose)
        assert r.status_code == 403 and r.headers["x-denial-code"] == "name_search_not_allowed"
    assert search(client, q=KHASRA).status_code == 200   # property identifiers still work


def test_name_search_needs_a_purpose_that_allows_it(signed_in):
    client, _ = signed_in("bank")
    assert search(client, q=NAME, purpose="purchase").status_code == 403
    assert search(client, q=NAME, purpose="loan").status_code == 200


def test_name_searches_are_rate_limited(signed_in, with_policy):
    with_policy(lambda d: d["name_search"].update(daily_limit=2))
    client, _ = signed_in("bank")
    assert [search(client, q=NAME, purpose="loan").status_code for _ in range(3)] == [200, 200, 429]
    assert search(client, q=KHASRA, purpose="loan").status_code == 200   # other searches are not limited


def test_name_search_can_be_made_to_require_a_reference(signed_in, with_policy):
    with_policy(lambda d: d["name_search"].update(require_reference=True))
    client, _ = signed_in("official")
    assert search(client, q=NAME, purpose="verification").status_code == 400
    assert search(client, q=NAME, purpose="verification", ref="F.12/2026").status_code == 200
    assert search(client, q=KHASRA, purpose="verification").status_code == 200


# ---------------------------------------------------------------- administrators and support searches
def test_admins_only_search_for_an_open_privacy_case(signed_in, make_user, other_client):
    # A citizen opens a request, which gives the administrator a case to work on.
    login(other_client, make_user("citizen"))
    me = other_client.get("/api/me").json()
    ref = other_client.post("/api/privacy/requests", headers={"X-CSRF-Token": me["csrf"]},
                            json={"kind": "access", "subject": "My data", "description": "Please send it."}).json()["ref"]
    client, _ = signed_in("admin")
    assert search(client, purpose="support").headers["x-denial-code"] == "reference_required"
    assert search(client, purpose="support", ref="PR-999999").headers["x-denial-code"] == "reference_not_open_case"
    assert search(client, purpose="support", ref=ref).status_code == 200
    assert search(client, q=NAME, purpose="support", ref=ref).status_code == 200
    other_client.post(f"/api/privacy/requests/{ref}/withdraw", headers={"X-CSRF-Token": me["csrf"]})
    assert search(client, purpose="support", ref=ref).headers["x-denial-code"] == "reference_not_open_case"


def test_policy_cannot_let_admins_search_freely(database):
    with db.session() as s:
        data = copy.deepcopy(governance.active(s)[1].policy)
    data["purposes"]["purchase"]["roles"].append("admin")
    with pytest.raises(governance.PolicyError, match="administrators"):
        governance.Policy.from_dict(data)


# ---------------------------------------------------------------- organisations
def test_bank_and_official_users_need_an_organisation(make_user, client):
    for role, purpose in (("bank", "loan"), ("official", "verification")):
        client.cookies.clear()
        login(client, make_user(role, org=None))
        r = search(client, purpose=purpose)
        assert r.status_code == 403 and r.headers["x-denial-code"] == "no_organisation"


def test_a_suspended_organisation_loses_access(make_user, client):
    name = "Suspended Test Bank (synthetic)"
    oid = org_id(name, "bank")
    email = make_user("bank", org=(name, "bank"))
    login(client, email)
    assert search(client, purpose="loan").status_code == 200
    with db.session() as s:
        s.get(Organisation, oid).is_active = False
        s.commit()
    try:
        r = search(client, purpose="loan")
        assert r.status_code == 403 and r.headers["x-denial-code"] == "organisation_inactive"
    finally:
        with db.session() as s:
            s.get(Organisation, oid).is_active = True
            s.commit()


def test_review_queue_needs_a_government_organisation(make_user, client):
    login(client, make_user("official", org=None))
    assert client.get("/api/review").status_code == 403
    csrf = client.get("/api/me").json()["csrf"]
    r = client.post("/api/review/decision", headers={"X-CSRF-Token": csrf},
                    json={"source": "CERSAI", "ref": "400000010010", "decision": "reject"})
    assert r.status_code == 403
    assert client.get("/api/me").json()["can"]["decide"] is False


def test_admin_assigns_organisations_with_kind_checks(signed_in, make_user):
    official = make_user("official", org=None)
    client, csrf = signed_in("admin")
    h = {"X-CSRF-Token": csrf}
    bank_org = org_id("Test Bank (synthetic)", "bank")
    gov_org = org_id("Test Revenue Department (synthetic)", "government")
    r = client.post("/api/admin/users/organisation", headers=h,
                    json={"email": official, "organisation_id": bank_org, "note": "wrong"})
    assert r.status_code == 400
    r = client.post("/api/admin/users/organisation", headers=h,
                    json={"email": official, "organisation_id": gov_org, "note": "joined department"})
    assert r.status_code == 200
    with db.session() as s:
        assert s.scalar(select(User.organisation_id).where(User.email == official)) == gov_org
        assert s.scalar(select(func.count()).select_from(AuditEntry).where(
            AuditEntry.action == "user_organisation_changed", AuditEntry.query == official)) == 1


# ---------------------------------------------------------------- isolation between users and organisations
def _new_request(client, csrf, **kw):
    body = {"kind": "access", "subject": "Copy of my data", "description": "Synthetic test request.", **kw}
    r = client.post("/api/privacy/requests", json=body, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 201, r.text
    return r.json()


def test_requests_are_visible_only_to_their_requester_and_admins(make_user, client, other_client):
    a = make_user("bank")                                                 # Test Bank
    b = make_user("bank", org=("Other Test Bank (synthetic)", "bank"))   # a different bank
    csrf_a = login(client, a)
    req = _new_request(client, csrf_a)
    csrf_b = login(other_client, b)
    ref = req["ref"]
    assert other_client.get(f"/api/privacy/requests/{ref}").status_code == 404
    assert other_client.post(f"/api/privacy/requests/{ref}/reply", json={"note": "x"},
                             headers={"X-CSRF-Token": csrf_b}).status_code == 404
    assert other_client.post(f"/api/privacy/requests/{ref}/withdraw", headers={"X-CSRF-Token": csrf_b}).status_code == 404
    assert ref not in {r["ref"] for r in other_client.get("/api/privacy/requests").json()["items"]}
    assert other_client.get("/api/admin/privacy/requests").status_code == 403
    # a colleague in the same bank can't see it either
    other_client.cookies.clear()
    login(other_client, make_user("bank"))
    assert other_client.get(f"/api/privacy/requests/{ref}").status_code == 404


def test_my_data_contains_only_my_own_activity(make_user, client, other_client):
    a, b = make_user("citizen"), make_user("bank")
    login(client, a)
    login(other_client, b)
    search(client, q="Mundka 23//4")
    search(other_client, q=NAME, purpose="loan")
    mine = client.get("/api/privacy/my-data").json()
    assert mine["account"]["email"] == a
    queries = {s["query"] for s in mine["searches"]}
    assert "Mundka 23//4" in queries and NAME not in queries
    assert last_audit(a, "privacy_my_data_viewed") is not None


def test_audit_entries_record_the_users_organisation(make_user, client):
    email = make_user("bank")
    login(client, email)
    search(client, purpose="loan")
    with db.session() as s:
        org = s.scalar(select(Organisation).where(Organisation.name == "Test Bank (synthetic)"))
    assert last_audit(email, "search").organisation_id == org.id


# ---------------------------------------------------------------- the admin dashboard is for admins only
ADMIN_GETS = ["/api/admin/privacy/overview", "/api/admin/privacy/policy", "/api/admin/privacy/retention/runs",
              "/api/admin/privacy/holds", "/api/admin/privacy/requests", "/api/admin/privacy/incidents",
              "/api/admin/privacy/access-review", "/api/admin/organisations"]
ADMIN_POSTS = [("/api/admin/privacy/policy", {"policy": {}, "note": "x"}),
               ("/api/admin/privacy/retention/preview", None),
               ("/api/admin/privacy/retention/run", {"note": "x", "confirm": True}),
               ("/api/admin/privacy/holds", {"reason": "x", "category": "search_history"}),
               ("/api/admin/privacy/incidents", {"title": "x", "description": "x", "severity": "low"}),
               ("/api/admin/privacy/access-review", {"days": 30, "note": "x"}),
               ("/api/admin/organisations", {"name": "Evil Org", "kind": "bank"})]


@pytest.mark.parametrize("role", ["citizen", "bank", "official"])
def test_privacy_admin_routes_refuse_other_roles(signed_in, role):
    client, csrf = signed_in(role)
    for path in ADMIN_GETS:
        assert client.get(path).status_code == 403, path
    for path, body in ADMIN_POSTS:
        assert client.post(path, json=body, headers={"X-CSRF-Token": csrf}).status_code == 403, path


def test_privacy_routes_need_sign_in_and_csrf(client, signed_in):
    client.cookies.clear()
    for path in ADMIN_GETS + ["/api/privacy/my-data", "/api/privacy/requests", "/api/privacy/notice"]:
        assert client.get(path).status_code == 401, path
    client, _ = signed_in("admin")
    for path, body in ADMIN_POSTS:
        assert client.post(path, json=body).status_code == 403, path   # no CSRF token
