import pytest
from sqlalchemy import func, select

from property_check import db
from property_check.models import AuditEntry, RecordLink, ReviewDecision
from property_check.pipeline import ingest

from .conftest import DATA

pytestmark = pytest.mark.usefixtures("clean_decisions")


def queue(client):
    return client.get("/api/review").json()["items"]


def first(items, **match):
    return next(i for i in items if all(i.get(k) == v for k, v in match.items()))


def decide(client, csrf, item, decision, property_id=None, note=""):
    return client.post("/api/review/decision", headers={"X-CSRF-Token": csrf}, json={
        "source": item["source"], "ref": item["ref"], "decision": decision,
        "property_id": property_id, "note": note})


def link(source, ref):
    with db.session() as s:
        return s.get(RecordLink, (source, ref))


def test_confirm_updates_the_report_and_audit(signed_in):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"] and i["suggested"] and i["source"] == "CERSAI")
    pid = item["suggested"]["pid"]
    r = decide(client, csrf, item, "confirm", note="matches the deed")
    assert r.status_code == 200, r.text
    assert link(item["source"], item["ref"]).status == "confirmed"
    report = client.get(f"/api/property/{pid}", params={"purpose": "verification"}).json()
    loan = next(l for l in report["loans"] if item["ref"] in l["refs"].values())
    assert loan["needs_review"] is False
    with db.session() as s:
        assert s.scalar(select(AuditEntry).where(AuditEntry.action == "review_confirm",
                                                 AuditEntry.outcome.contains("matches the deed")))


def test_undo_restores_the_original_suggestion(signed_in):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"] and i["suggested"])
    decide(client, csrf, item, "reject")
    assert link(item["source"], item["ref"]).status == "rejected"
    assert decide(client, csrf, first(queue(client), ref=item["ref"]), "reopen").status_code == 200
    restored = first(queue(client), ref=item["ref"])
    assert restored["pending"] and restored["suggested"]["pid"] == item["suggested"]["pid"]


def test_picking_between_candidates(signed_in):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"] and i["candidates"])
    choice = item["candidates"][-1]["pid"]
    assert decide(client, csrf, item, "confirm", property_id=choice).status_code == 200
    assert first(queue(client), ref=item["ref"])["linked"]["pid"] == choice


def test_invalid_decision_changes_nothing(signed_in):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"])
    with db.session() as s:
        before = s.scalar(select(func.count()).select_from(ReviewDecision))
    r = decide(client, csrf, item, "confirm", property_id="P-999999")
    assert r.status_code == 409
    assert decide(client, csrf, item, "reopen").status_code == 409  # nothing to undo
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(ReviewDecision)) == before
    assert link(item["source"], item["ref"]).status == item["status"]


def test_decision_needs_csrf(signed_in):
    client, _ = signed_in("official")
    item = next(i for i in queue(client) if i["pending"])
    r = client.post("/api/review/decision", json={"source": item["source"], "ref": item["ref"], "decision": "reject"})
    assert r.status_code == 403


def test_decisions_survive_reingestion(signed_in):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"] and i["suggested"])
    decide(client, csrf, item, "reject")
    with db.session() as s:
        ingest(s, DATA)
    assert link(item["source"], item["ref"]).status == "rejected"
