import csv

import pytest
from sqlalchemy import select

from property_check.models import AuditEntry, Property, RecordLink
from property_check.pipeline import recompute

from .conftest import DATA


def read(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope="module")
def truth_to_public(database):
    """Answer-key property IDs (PROP-0001) -> this database's public IDs (P-000123)."""
    from property_check import db
    truth = {(r["source"], r["source_ref"]): r["property_id"] for r in read(DATA / "answer_key" / "matches.csv")}
    out = {}
    with db.session() as s:
        rows = s.execute(select(RecordLink.source, RecordLink.source_ref, Property.public_id)
                         .join(Property, Property.id == RecordLink.property_id)
                         .where(RecordLink.source.in_(("DORIS", "DLRC"))))
        for source, ref, public_id in rows:
            out.setdefault(truth[(source, ref)], public_id)
    return out


def test_purpose_is_required(signed_in):
    client, _ = signed_in("citizen")
    r = client.get("/api/search", params={"q": "Bawana 45//12"})
    assert r.status_code == 400 and "purpose" in r.json()["detail"].lower()


@pytest.mark.parametrize("row", read(DATA / "demo" / "demo_queries.csv"), ids=lambda r: r["search_input"])
def test_demo_queries(signed_in, truth_to_public, row):
    client, _ = signed_in("bank")
    r = client.get("/api/search", params={"q": row["search_input"], "purpose": "loan"})
    assert r.status_code == 200
    got = {x["pid"] for x in r.json()["results"]}
    expected = {truth_to_public[t] for t in row["expected_property_ids"].split(";")}
    assert expected <= got, f"{row['search_input']}: expected {expected}, got {got}"


def test_searches_and_report_views_are_audited(signed_in, session):
    client, _ = signed_in("citizen")
    r = client.get("/api/search", params={"q": "Mundka 23//4", "purpose": "legal"})
    pid = r.json()["results"][0]["pid"]
    client.get(f"/api/property/{pid}", params={"purpose": "legal"})
    actions = {(a.action, a.purpose, a.query) for a in session.scalars(select(AuditEntry))}
    assert ("search", "legal", "Mundka 23//4") in actions
    assert ("view_report", "legal", pid) in actions


def test_reports_carry_the_expected_warnings(signed_in, truth_to_public):
    client, _ = signed_in("official")
    flags = lambda prop: {f["type"] for f in client.get(
        f"/api/property/{truth_to_public[prop]}", params={"purpose": "verification"}).json()["flags"]}
    assert "owner_mismatch" in flags("PROP-0003")
    assert "multiple_active_charges" in flags("PROP-0007")
    assert "sale_with_active_charge" in flags("PROP-0008")
    assert "partial_khasra_sale" in flags("PROP-0009")


def test_public_ids_survive_a_rebuild(session):
    before = dict(session.execute(select(Property.match_key, Property.public_id)).all())
    recompute(session)
    session.commit()
    after = dict(session.execute(select(Property.match_key, Property.public_id)).all())
    assert before == after


def test_bad_property_ids_are_404(signed_in):
    client, _ = signed_in("citizen")
    assert client.get("/api/property/P-999999", params={"purpose": "purchase"}).status_code == 404
    assert client.get("/api/property/../etc", params={"purpose": "purchase"}).status_code == 404
