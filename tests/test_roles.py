import pytest


# Milestone 3 changed the last column: each role searches under a purpose its role may use, and
# administrators can't search at all without an open privacy case (see test_privacy_access.py).
@pytest.mark.parametrize("role,review,audit,purpose,search", [
    ("citizen", 403, 403, "purchase", 200),
    ("bank", 403, 403, "loan", 200),
    ("official", 200, 403, "verification", 200),
    ("admin", 200, 200, "purchase", 403),
])
def test_role_access(signed_in, role, review, audit, purpose, search):
    client, _ = signed_in(role)
    assert client.get("/api/review").status_code == review
    assert client.get("/api/audit").status_code == audit
    assert client.get("/api/search", params={"q": "Bawana 45//12", "purpose": purpose}).status_code == search


@pytest.mark.parametrize("role", ["citizen", "bank", "admin"])
def test_only_officials_can_decide(signed_in, role):
    client, csrf = signed_in(role)
    r = client.post("/api/review/decision", headers={"X-CSRF-Token": csrf},
                    json={"source": "CERSAI", "ref": "400000010010", "decision": "reject"})
    assert r.status_code == 403
