"""
Matching validation (Milestone 2), engine level: no database.

Scenario expectations come from the synthetic answer key (data/demo/answer_key). These
tests prove behaviour on synthetic data only; they say nothing about real-world accuracy.
"""
import copy
import csv
import random
import subprocess
import sys

import pytest

from property_check.evaluation import evaluate, load_sources, to_markdown
from property_check.matching import engine as E
from property_check.matching.config import MatchingConfig, MatchingConfigError, load_file
from property_check.processing import prepare_row

from .conftest import DATA, ROOT


@pytest.fixture(scope="module")
def rows():
    r, _, _ = load_sources(DATA)
    return r


@pytest.fixture(scope="module")
def eng(rows):
    return E.build_from_rows(rows, prepare=prepare_row)


@pytest.fixture(scope="module")
def truth():
    with open(DATA / "answer_key" / "matches.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope="module")
def result():
    return evaluate(DATA)


def scenario_records(truth, title_start):
    with open(DATA / "demo" / "scenarios.csv", newline="", encoding="utf-8") as f:
        sid = next(r["scenario"] for r in csv.DictReader(f) if r["title"].startswith(title_start))
    return [t for t in truth if t["scenario"] == sid]


def match(eng, t):
    return eng.match_index[(t["source"], t["source_ref"])]


def loan_of(eng, truth, title):
    return next(match(eng, t) for t in scenario_records(truth, title) if t["source"] in ("CERSAI", "MCA21"))


def engine_pid_for(eng, truth, true_pid):
    """The engine property that holds the deeds/land records of a true property."""
    anchors = {match(eng, t)["pid"] for t in truth
               if t["property_id"] == true_pid and t["source"] in ("DORIS", "DLRC") and t["expected_status"] == "auto"}
    assert len(anchors) == 1
    return anchors.pop()


# ---------------------------------------------------------------- whole answer key
def test_every_record_reaches_its_expected_outcome(result):
    cm = result["confusion_matrix"]
    for expected, row in cm.items():
        assert row[expected] == sum(row.values()), f"{expected}: {row}"
    k = result["linking"]
    assert (k["fp"], k["fn"]) == (0, 0)
    assert k["precision"] == 1.0 and k["recall"] == 1.0
    assert k["review"] > 0 and k["unmatched"] > 0 and k["rejected"] > 0  # all outcomes are exercised


def test_every_scenario_passes(result):
    failed = [s for s in result["scenarios"] if not s["passed"]]
    assert not failed, failed
    assert result["scenarios_total"] >= 25


def test_flags_and_loan_deduplication(result):
    f, d = result["flags"], result["dedupe"]
    assert f["missed"] == [] and f["spurious"] == [] and f["correct"] == f["expected"]
    assert d["false_merges"] == [] and d["not_merged"] == []
    assert d["merged_correctly"] == d["loans_in_both_registries"] > 0


def test_answer_key_covers_the_required_challenges(truth):
    tags = {tag for t in truth for tag in t["matching_challenges"].split("|") if tag}
    for required in ("surname_spelling", "namesake", "devanagari", "cross_script", "incomplete_address",
                     "wrong_house_number", "loan_before_purchase", "partial_khasra_number",
                     "date_differs_across_registries", "missing_registration_no", "no_address", "vague"):
        assert required in tags, required


# ---------------------------------------------------------------- correct, incorrect, ambiguous
def test_correct_match_links_automatically_with_evidence(eng, truth):
    m = loan_of(eng, truth, "Same person, different spellings")
    assert m["status"] == "auto"
    ev = m["evidence"]
    assert ev["algorithm_version"] == E.ALGORITHM_VERSION and ev["confidence_band"] == "high"
    names = {s["name"]: s for s in ev["signals"]}
    assert names["address"]["verdict"] == "supports" and names["ownership_on_loan_date"]["verdict"] == "supports"
    assert ev["reasons"]


def test_loan_address_pointing_at_the_neighbour_is_not_linked(eng, truth):
    recs = scenario_records(truth, "Loan address points to the neighbour")
    wrong = next(t for t in recs if "wrong_house_number" in t["matching_challenges"])
    m = match(eng, wrong)
    assert m["status"] == "review" and m["pid"] is None
    owned = engine_pid_for(eng, truth, wrong["property_id"])
    assert owned in m["evidence"]["candidates"]
    assert any(s["name"] == "borrower_property" and s["verdict"] == "against" for s in m["evidence"]["signals"])
    neighbour = next(p for p in eng.props if p.house == "M-41")
    assert all(c["ref"] != wrong["source_ref"] for c in neighbour.links)


def test_namesakes_with_a_vague_address_are_not_guessed(eng, truth):
    m = loan_of(eng, truth, "Two Amit Sharmas")
    assert m["status"] == "review" and m["pid"] is None
    assert len(m["evidence"]["candidates"]) == 2 and m["evidence"]["confidence_band"] == "low"


def test_same_name_different_people_stay_apart(eng, truth):
    loans = [match(eng, t) for t in truth if t["scenario"] in ("S11", "S12") and t["source"] == "CERSAI"]
    assert len(loans) == 2 and len({m["pid"] for m in loans}) == 2
    assert all(m["status"] == "auto" for m in loans)


def test_incomplete_address_goes_to_review_with_a_suggestion(eng, truth):
    t = next(t for t in scenario_records(truth, "House number without its block") if t["source"] == "CERSAI")
    m = match(eng, t)
    assert m["status"] == "review" and m["pid"] == engine_pid_for(eng, truth, t["property_id"])
    assert m["evidence"]["confidence_band"] == "medium"
    assert any("block letter" in r for r in m["evidence"]["reasons"])


def test_address_of_only_new_delhi_is_never_automatic(eng, truth):
    m = loan_of(eng, truth, "Address is just 'NEW DELHI'")
    assert m["status"] == "review"
    assert next(s for s in m["evidence"]["signals"] if s["name"] == "address")["score"] is None


# ---------------------------------------------------------------- conflicting ownership
def test_loan_dated_before_purchase_needs_review(eng, truth):
    m = loan_of(eng, truth, "Loan dated before the purchase")
    assert m["status"] == "review"
    sig = {s["name"]: s for s in m["evidence"]["signals"]}
    assert sig["ownership_on_loan_date"]["verdict"] == "against" and sig["ownership_ever"]["verdict"] == "supports"


def test_mutation_before_sale_is_flagged_not_resolved(eng, truth):
    t = next(t for t in scenario_records(truth, "Mutation before the sale") if t["source"] == "DLRC")
    p = next(p for p in eng.props if p.pid == match(eng, t)["pid"])
    assert [f for f in p.flags if f[0] == "ownership_date_conflict"]
    assert len(p.ror) == 1 and len(p.deeds) == 1  # both records kept as they are


def test_partial_khasra_deed_is_not_attached_to_any_parcel(eng, truth):
    t = next(t for t in scenario_records(truth, "Khasra number without its killa") if t["source"] == "DORIS")
    m = match(eng, t)
    assert m["status"] == "review" and m["pid"] is None and len(m["evidence"]["candidates"]) == 2
    assert all(d["ref"] != t["source_ref"] for p in eng.props for d in p.deeds)


# ---------------------------------------------------------------- duplicates and transliteration
def test_same_loan_in_two_registries_is_one_loan_and_a_second_loan_is_not_merged(eng, truth):
    recs = scenario_records(truth, "One loan filed twice")
    p = next(p for p in eng.props if p.pid == match(eng, recs[0])["pid"])
    groups = sorted(sorted(g["by_source"]) for g in p.charges)
    assert groups == [["CERSAI", "MCA21"], ["CERSAI", "MCA21"]]
    first = min(p.charges, key=lambda g: g["created"])
    assert first["by_source"]["CERSAI"]["created"] != first["by_source"]["MCA21"]["created"]


@pytest.mark.parametrize("title", ["Hindi deed, English loan", "Hindi land record"])
def test_hindi_records_match_only_after_transliteration(rows, truth, title):
    loan = next(t for t in scenario_records(truth, title) if t["source"] == "CERSAI")
    with_t = E.build_from_rows(rows, prepare=prepare_row)
    without = E.build_from_rows(rows)
    assert match(with_t, loan)["status"] == "auto"
    assert match(without, loan)["status"] != "auto"


def test_missing_registration_number_is_rejected_not_matched(result):
    rej = [r for r in result["rejections"] if r["source"] == "DORIS"]
    assert len(rej) == 1 and rej[0]["ref"] == "" and "missing record ID" in "; ".join(rej[0]["reasons"])


def test_orphan_loan_stays_unmatched(eng, truth):
    t = next(t for t in truth if t["expected_status"] == "unmatched")
    m = match(eng, t)
    assert m["status"] == "unmatched" and m["pid"] is None and m["evidence"]["confidence_band"] == "none"


# ---------------------------------------------------------------- explainability and consistency
def test_every_decision_carries_complete_evidence(eng):
    for m in eng.matches:
        ev = m["evidence"]
        assert set(ev) >= {"algorithm_version", "outcome", "confidence", "confidence_band", "signals", "reasons",
                           "candidates"}
        assert ev["outcome"] == m["status"] and ev["reasons"] and ev["signals"]
        for s in ev["signals"]:
            assert s["verdict"] in ("supports", "against", "neutral") and s["detail"]


def test_rebuild_is_deterministic_and_preserves_input(rows):
    before = copy.deepcopy(rows)
    a = E.build_from_rows(rows, prepare=prepare_row)
    shuffled = {k: random.Random(5).sample(v, len(v)) for k, v in rows.items()}
    b = E.build_from_rows(shuffled, prepare=prepare_row)
    assert rows == before  # the engine never modifies source rows
    def key(e):
        by_id = {p.pid: p for p in e.props}
        return sorted((m["source"], m["ref"], m["status"], m["confidence"],
                       E.match_key(by_id[m["pid"]]) if m["pid"] else None) for m in e.matches)
    assert key(a) == key(b)
    assert [m["evidence"] for m in sorted(a.matches, key=lambda m: (m["source"], m["ref"]))] == \
           [m["evidence"] for m in sorted(b.matches, key=lambda m: (m["source"], m["ref"]))]


# ---------------------------------------------------------------- thresholds
def test_threshold_validation():
    with pytest.raises(ValueError, match="Unknown"):
        E.Thresholds.from_dict({"nmae_ok": 0.7})
    with pytest.raises(ValueError, match="between 0 and 1"):
        E.Thresholds.from_dict({"name_ok": 1.5})
    with pytest.raises(ValueError, match="whole number"):
        E.Thresholds.from_dict({"same_charge_days": 3.5})
    with pytest.raises(ValueError, match="number"):
        E.Thresholds.from_dict({"name_ok": "0.7"})
    assert E.Thresholds.from_dict({}) == E.DEFAULT_THRESHOLDS


def test_config_file_matches_engine_defaults_and_hash_is_stable(tmp_path):
    cfg = load_file()
    assert cfg.algorithm_version == E.ALGORITHM_VERSION and cfg.thresholds == E.DEFAULT_THRESHOLDS
    assert cfg.config_hash == load_file().config_hash
    bad = tmp_path / "m.toml"
    bad.write_text("[thresholds]\nname_ok = 2\n")
    with pytest.raises(MatchingConfigError):
        load_file(bad)


def test_evaluator_detects_loose_and_strict_thresholds():
    loose = evaluate(DATA, MatchingConfig(E.ALGORITHM_VERSION, E.Thresholds(name_ok=0.0, name_strong=0.0,
                                                                            ownership_grace_days=4000)))
    assert loose["linking"]["fp"] > 0 and loose["linking"]["precision"] < 1
    strict = evaluate(DATA, MatchingConfig(E.ALGORITHM_VERSION, E.Thresholds(address_ok=0.95, name_ok=0.99)))
    assert strict["linking"]["fn"] > 0 and strict["linking"]["fp"] == 0
    assert strict["linking"]["review"] > evaluate(DATA)["linking"]["review"]


def test_evaluator_refuses_a_config_for_another_algorithm():
    with pytest.raises(ValueError, match="algorithm"):
        evaluate(DATA, MatchingConfig("0.0.1", E.DEFAULT_THRESHOLDS))


def test_report_states_it_is_synthetic(result):
    md = to_markdown(result)
    assert "Synthetic data only" in md and "Confusion matrix" in md
    assert result["disclaimer"].startswith("Synthetic data only")


def test_held_out_synthetic_dataset_has_no_wrong_automatic_links(tmp_path):
    """Regression on data the engine was not tuned on: a different seed, more background records."""
    subprocess.run([sys.executable, "-I", str(ROOT / "tools" / "generate_demo_data.py"), str(tmp_path), "200", "7"],
                   check=True, capture_output=True)
    r = evaluate(tmp_path)
    assert r["linking"]["fp"] == 0, r["false_positives"]
    assert r["flags"]["spurious"] == [] and r["dedupe"]["false_merges"] == []
    assert r["scenarios_passed"] == r["scenarios_total"]


def test_transliterated_names_keep_their_original_script(eng, truth):
    deed = next(t for t in scenario_records(truth, "Hindi deed, English loan") if t["source"] == "DORIS")
    p = next(p for p in eng.props if p.pid == match(eng, deed)["pid"])
    buyer = p.deeds[0]["buyers"][0]
    assert "मीरा जोशी" in buyer.raw and buyer.tokens and all(t.isascii() for t in buyer.tokens)
    land = next(t for t in scenario_records(truth, "Hindi land record") if t["source"] == "DLRC")
    owner = next(p for p in eng.props if p.pid == match(eng, land)["pid"]).ror[0]["owner"]
    assert "बलवान सिंह" in owner.raw and owner.father  # father's name still parsed from the transliteration
