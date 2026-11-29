import pytest


@pytest.mark.parametrize("role,review,audit", [
    ("citizen", 403, 403),
    ("bank", 403, 403),
    ("official", 200, 403),
    ("admin", 200, 200),
])
def test_role_access(signed_in, role, review, audit):
    client, _ = signed_in(role)
    assert client.get("/api/review").status_code == review
    assert client.get("/api/audit").status_code == audit
    assert client.get("/api/search", params={"q": "Bawana 45//12", "purpose": "purchase"}).status_code == 200


@pytest.mark.parametrize("role", ["citizen", "bank", "admin"])
def test_only_officials_can_decide(signed_in, role):
    client, csrf = signed_in(role)
    r = client.post("/api/review/decision", headers={"X-CSRF-Token": csrf},
                    json={"source": "CERSAI", "ref": "400000010010", "decision": "reject"})
    assert r.status_code == 403
