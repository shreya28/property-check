"""
Versioned matching configuration, decision history and stored evidence (database level).
"""
import json

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from property_check import db, pipeline
from property_check.cli import main as cli
from property_check.matching import engine as E
from property_check.matching.config import MatchingConfig, load_file
from property_check.models import (AuditEntry, MatchDecisionHistory, MatchingConfigRow, Property, RecordLink,
                                   SourceRecord)

from .test_review import decide, queue

STRICT = MatchingConfig(E.ALGORITHM_VERSION, E.Thresholds(name_ok=0.99))


@pytest.fixture
def restore_config(database):
    """Tests that activate another configuration switch back to the file's afterwards."""
    yield
    with db.session() as s:
        if pipeline.active_config(s).config_hash != load_file().config_hash:
            pipeline.activate_config(s, load_file(), "restore after test", actor="tests")
        s.commit()


def snapshot(s):
    return {(l.source, l.source_ref): (l.status, l.property_id, l.confidence, l.reason, json.dumps(l.details, sort_keys=True),
                                       l.algorithm_version, l.config_id)
            for l in s.scalars(select(RecordLink))}


def history_count(s, **where):
    q = select(func.count()).select_from(MatchDecisionHistory)
    for k, v in where.items():
        q = q.where(getattr(MatchDecisionHistory, k) == v)
    return s.scalar(q)


def test_first_build_bootstraps_the_file_config_and_logs_every_decision(session):
    cfg = pipeline.active_config(session, bootstrap=False)
    assert cfg is not None and cfg.config_hash == load_file().config_hash and cfg.activated_by == "system"
    links = session.scalars(select(RecordLink)).all()
    assert links and all(l.algorithm_version == E.ALGORITHM_VERSION and l.config_id == cfg.id for l in links)
    assert all(l.details["evidence"]["signals"] and l.details["evidence"]["algorithm_version"] == E.ALGORITHM_VERSION
               for l in links)
    logged = {(h.source, h.source_ref) for h in session.scalars(
        select(MatchDecisionHistory).where(MatchDecisionHistory.cause == "new_record"))}
    assert {(l.source, l.source_ref) for l in links} <= logged


def test_no_internal_engine_ids_leak_into_stored_decisions(session):
    for l in session.scalars(select(RecordLink)):
        assert "EP-" not in l.reason and "EP-" not in json.dumps(l.details), (l.source, l.source_ref)


def test_editing_the_config_file_does_not_change_decisions(session, tmp_path, monkeypatch):
    pipeline.recompute(session)  # baseline: other tests may have left derived data stale
    session.commit()
    before, n_hist = snapshot(session), history_count(session)
    strict = tmp_path / "matching.toml"
    strict.write_text('[matching]\nalgorithm_version = "%s"\n[thresholds]\nname_ok = 0.99\n' % E.ALGORITHM_VERSION)
    monkeypatch.setenv("PC_MATCHING_CONFIG", str(strict))
    pipeline.recompute(session)
    session.commit()
    assert snapshot(session) == before and history_count(session) == n_hist


def test_rebuild_twice_gives_identical_results(session):
    pipeline.recompute(session)
    session.commit()
    first, ids, n_hist = snapshot(session), dict(session.execute(select(Property.match_key, Property.public_id)).all()), \
        history_count(session)
    pipeline.recompute(session)
    session.commit()
    assert snapshot(session) == first
    assert dict(session.execute(select(Property.match_key, Property.public_id)).all()) == ids
    assert history_count(session) == n_hist  # nothing changed, so nothing logged


@pytest.mark.usefixtures("restore_config")
def test_diff_then_activate_logs_exactly_the_changes(session):
    diff = pipeline.matching_diff(session, STRICT)
    session.rollback()
    assert diff["changes"], "a much stricter name threshold must change some decisions"
    assert all(c["from_status"] == "auto" or c["to_status"] != "auto" for c in diff["changes"])  # never loosens
    records = session.scalar(select(func.count()).select_from(SourceRecord))
    out = pipeline.activate_config(session, STRICT, "tighten names for test", actor="tests")
    session.commit()
    assert out["changed"] and out["recompute"]["decisions_changed"] == len(diff["changes"])
    new_id = out["config_id"]
    assert history_count(session, cause="config_activated", config_id=new_id) == len(diff["changes"])
    assert all(l.config_id == new_id for l in session.scalars(select(RecordLink)))
    assert session.scalar(select(func.count()).select_from(SourceRecord)) == records  # evidence untouched
    assert session.scalar(select(func.count()).select_from(MatchingConfigRow).where(MatchingConfigRow.is_active)) == 1
    entry = session.scalars(select(AuditEntry).where(AuditEntry.action == "matching_activate")
                            .order_by(AuditEntry.id.desc())).first()
    assert entry and "tighten names" in entry.outcome
    again = pipeline.activate_config(session, STRICT, "same again", actor="tests")
    assert not again["changed"]


def test_activation_requires_a_reason_and_the_running_algorithm(session):
    with pytest.raises(ValueError, match="why"):
        pipeline.activate_config(session, STRICT, "  ")
    with pytest.raises(pipeline.MatchingVersionError):
        pipeline.activate_config(session, MatchingConfig("1.0.0", E.DEFAULT_THRESHOLDS), "old algorithm")
    session.rollback()


def test_algorithm_upgrade_does_not_silently_rematch(session, monkeypatch):
    before = snapshot(session)
    monkeypatch.setattr(E, "ALGORITHM_VERSION", "9.9.9")
    with pytest.raises(pipeline.MatchingVersionError, match="Nothing was re-matched"):
        pipeline.recompute(session)
    session.rollback()
    assert snapshot(session) == before


def test_algorithm_upgrade_pauses_review_decisions(clean_decisions, signed_in, monkeypatch):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"] and i["suggested"])
    monkeypatch.setattr(E, "ALGORITHM_VERSION", "9.9.9")
    r = decide(client, csrf, item, "confirm")
    assert r.status_code == 409 and "algorithm" in r.json()["detail"]


def test_review_decision_is_logged_with_its_cause(signed_in, clean_decisions):
    client, csrf = signed_in("official")
    item = next(i for i in queue(client) if i["pending"] and i["suggested"])
    assert decide(client, csrf, item, "confirm").status_code == 200
    with db.session() as s:
        h = s.scalars(select(MatchDecisionHistory).where(MatchDecisionHistory.source == item["source"],
                                                         MatchDecisionHistory.source_ref == item["ref"])
                      .order_by(MatchDecisionHistory.id.desc())).first()
        assert h.cause == "review_decision" and (h.old_status, h.new_status) == ("review", "confirmed")
        assert h.new_property == item["suggested"]["pid"]
        assert h.evidence["outcome"] == "confirmed" and len(h.evidence["reasons"]) >= 2


@pytest.mark.parametrize("statement", [
    "UPDATE match_decision_history SET new_status = 'auto'",
    "DELETE FROM match_decision_history",
    "TRUNCATE match_decision_history",
])
def test_decision_history_is_append_only(session, statement):
    with pytest.raises(DBAPIError, match="append-only"):
        session.execute(text(statement))
    session.rollback()


@pytest.mark.parametrize("statement", [
    "UPDATE matching_configs SET thresholds = '{}'::jsonb",
    "UPDATE matching_configs SET is_active = true WHERE NOT is_active",
    "DELETE FROM matching_configs",
    "TRUNCATE matching_configs CASCADE",
])
def test_matching_configs_are_immutable(session, statement):
    with pytest.raises(DBAPIError, match="matching_configs"):
        session.execute(text(statement))
    session.rollback()


def test_review_queue_and_report_show_evidence(signed_in):
    client, _ = signed_in("official")
    items = queue(client)
    pending = [i for i in items if i["pending"]]
    assert pending and all(i["evidence"]["signals"] and i["algorithm_version"] == E.ALGORITHM_VERSION for i in pending)
    pid = next(i["suggested"]["pid"] for i in pending if i["suggested"])
    report = client.get(f"/api/property/{pid}", params={"purpose": "verification"}).json()
    assert report["sources"] and all(s["evidence"]["reasons"] for s in report["sources"])
    assert "EP-" not in json.dumps(report) and "EP-" not in json.dumps(items)


def test_admin_sees_matching_configuration(signed_in):
    client, _ = signed_in("admin")
    m = client.get("/api/admin/sources").json()["matching"]
    assert m["engine_version"] == E.ALGORITHM_VERSION and not m["version_mismatch"] and not m["file_differs"]
    assert m["active"]["thresholds"] == load_file().thresholds.as_dict()
    assert m["history_by_cause"]["new_record"] > 0
    client2, _ = signed_in("bank")
    assert client2.get("/api/admin/sources").status_code == 403


def test_evaluate_command_writes_reports(tmp_path, capsys):
    cli(["evaluate", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert "Synthetic data only" in out and "Precision" in out
    data = json.loads((tmp_path / "evaluation.json").read_text())
    assert data["linking"]["fp"] == 0 and data["algorithm_version"] == E.ALGORITHM_VERSION
    assert (tmp_path / "evaluation.md").read_text().startswith("# Matching evaluation")
    with pytest.raises(SystemExit):
        cli(["evaluate", "--out", str(tmp_path), "--min-precision", "1.01"])


def test_decisions_from_before_versioning_get_a_baseline_entry(session):
    l = session.scalars(select(RecordLink).where(RecordLink.status == "auto")).first()
    session.execute(text("UPDATE record_links SET algorithm_version = '' WHERE source = :s AND source_ref = :r"),
                    {"s": l.source, "r": l.source_ref})
    stats = pipeline.recompute(session)
    session.commit()
    assert stats["decisions_changed"] == 0 and stats["history_entries"] == 1
    h = session.scalars(select(MatchDecisionHistory).order_by(MatchDecisionHistory.id.desc())).first()
    assert (h.source, h.source_ref, h.cause, h.old_status, h.new_status) == (l.source, l.source_ref, "baseline",
                                                                             "auto", "auto")
