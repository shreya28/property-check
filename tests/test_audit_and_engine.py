import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from property_check import db
from property_check.evaluation import evaluate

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
    """Regression guard: on the demo answer key every record must reach its expected outcome."""
    r = evaluate(DATA)
    k = r["linking"]
    assert k["fp"] == 0, r["false_positives"]
    assert k["fn"] == 0, r["false_negatives"]
    assert not r["clustering"]["clusters_mixing_properties"]
    assert all(r["confusion_matrix"][o][o] == sum(r["confusion_matrix"][o].values()) for o in r["confusion_matrix"])
