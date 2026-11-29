import csv
from collections import Counter, defaultdict

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from property_check import db
from property_check.matching import engine as E

from .conftest import DATA


@pytest.mark.parametrize("statement", [
    "UPDATE audit_log SET outcome = 'tampered'",
    "DELETE FROM audit_log",
    "TRUNCATE audit_log",
])
def test_audit_log_is_append_only(signed_in, statement):
    client, _ = signed_in("citizen")
    client.get("/api/search", params={"q": "Bawana 45//12", "purpose": "purchase"})  # make sure a row exists
    with db.session() as s:
        with pytest.raises(DBAPIError, match="append-only"):
            s.execute(text(statement))
        s.rollback()


def test_matching_accuracy_on_demo_data():
    """Regression guard: the engine must still get every automatic link right on the demo answer key."""
    eng = E.build(DATA)
    with open(DATA / "answer_key" / "matches.csv", newline="", encoding="utf-8") as f:
        truth = {(r["source"], r["source_ref"]): r for r in csv.DictReader(f)}
    votes = defaultdict(Counter)
    for m in eng.matches:
        if m["source"] in ("DORIS", "DLRC") and m["pid"]:
            votes[m["pid"]][truth[(m["source"], m["ref"])]["property_id"]] += 1
    emap = {pid: c.most_common(1)[0][0] for pid, c in votes.items()}
    assert all(len(c) == 1 for c in votes.values()), "a cluster mixes two properties"
    autos = [m for m in eng.matches if m["status"] == "auto"]
    wrong = [m for m in autos if emap.get(m["pid"]) != truth[(m["source"], m["ref"])]["property_id"]]
    assert not wrong
    should_auto = [k for k, r in truth.items() if r["expected_status"] == "auto"]
    got_auto = {(m["source"], m["ref"]) for m in autos}
    assert set(should_auto) <= got_auto
    held = [k for k, r in truth.items() if r["expected_status"] != "auto"]
    assert not (set(held) & got_auto), "a record that needs review was linked automatically"
