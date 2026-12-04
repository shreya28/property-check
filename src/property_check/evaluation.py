"""
Matching evaluation against a labelled answer key.

    property-check evaluate [--data data/demo] [--config config/matching.toml] [--out reports]

Runs the same path as production, without a database: each source CSV goes through its
connector and schema validation (invalid records are rejected exactly as a sync would),
then transliteration, then the matching engine. The engine never sees answer_key/.

Every number here describes the SYNTHETIC dataset it was run on. It says nothing about
accuracy on real registry data; that needs a labelled sample of real (properly
authorised, anonymised) records.

Outcomes. Each source record ends in exactly one of:
  auto       linked automatically
  review     held for a person (with or without a suggested property)
  unmatched  no property found
  rejected   failed schema validation; never matched

Definitions (a "link" is an automatic link):
  TP  auto-linked to the correct property, and the answer key expects an automatic link
  FP  auto-linked when it shouldn't be: wrong property, or the record should have gone to
      review / stayed unmatched / been rejected (an unsafe automatic link)
  FN  the answer key expects an automatic link to a property and the engine didn't make it
  precision = TP / (TP + FP)    recall = TP / (TP + FN)    F1 = harmonic mean
  automatic coverage = share of records linked automatically
"""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .connectors import registry
from .connectors.base import ConnectorConfig
from .connectors.csv_connector import CsvConnector
from .matching import engine as E
from .matching.config import MatchingConfig, load_file
from .processing import prepare_row
from .sync import record_problems

OUTCOMES = ("auto", "review", "unmatched", "rejected")


def _read(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _ratio(a, b):
    return round(a / b, 4) if b else None


def load_sources(data_dir: Path):
    """Source rows by engine record type, plus rejections keyed by (source, row_number)."""
    rows, rejected, dataset = defaultdict(list), {}, hashlib.sha256()
    for spec in registry.specs():
        if not spec.feeds or not spec.csv_file:
            continue
        path = data_dir / "sources" / spec.csv_file
        if not path.exists():
            continue
        dataset.update(path.read_bytes())
        conn = CsvConnector(spec, ConnectorConfig(spec.source, "csv", settings={"path": str(path)}))
        seen = set()
        for page in conn.pages(None):
            diff = spec.schema.diff(page.columns)
            if diff.missing or diff.unexpected:
                raise ValueError(f"{spec.source}: CSV fields don't match the schema "
                                 f"(missing {diff.missing}, unexpected {diff.unexpected}).")
            for raw in page.records:
                row = conn.normalize(raw)
                reasons = record_problems(spec.schema, raw, row, page.columns, seen)
                if reasons:
                    rejected[(spec.feeds, raw.row_number)] = {"ref": raw.ref, "reasons": reasons}
                    continue
                seen.add(raw.ref)
                rows[spec.feeds].append(row)
    return rows, rejected, dataset.hexdigest()[:16]


def evaluate(data_dir: str | Path = "data/demo", config: MatchingConfig | None = None) -> dict:
    data_dir = Path(data_dir)
    key_dir = data_dir / "answer_key"
    if not (key_dir / "matches.csv").exists():
        raise FileNotFoundError(f"No answer key at {key_dir}/matches.csv")
    config = config or load_file()
    if config.algorithm_version != E.ALGORITHM_VERSION:
        raise ValueError(f"Config is for algorithm {config.algorithm_version}; the engine is {E.ALGORITHM_VERSION}.")
    rows, rejected, dataset_hash = load_sources(data_dir)
    eng = E.build_from_rows(rows, config.thresholds, prepare=prepare_row)
    truth = _read(key_dir / "matches.csv")

    # Predicted outcome for every labelled record.
    def predicted(t):
        rej = rejected.get((t["source"], int(t["row_number"]))) if t.get("row_number") else None
        if rej is not None and rej["ref"] == t["source_ref"]:
            return "rejected", None
        m = eng.match_index.get((t["source"], t["source_ref"]))
        return (m["status"], m) if m else ("unmatched", None)

    preds = [(t, *predicted(t)) for t in truth]

    # Map engine properties to true properties by majority vote of their ownership records.
    votes = defaultdict(Counter)
    for t, out, m in preds:
        if m and m["pid"] and t["source"] in ("DORIS", "DLRC") and out == "auto":
            votes[m["pid"]][t["property_id"]] += 1
    emap = {pid: c.most_common(1)[0][0] for pid, c in votes.items()}
    true_props = {t["property_id"] for t in truth if t["property_id"] != "NONE"}
    clustering = {
        "true_properties": len(true_props),
        "true_properties_found": len(set(emap.values())),
        "clusters_mixing_properties": sorted(pid for pid, c in votes.items() if len(c) > 1),
        "properties_split": sorted(p for p, n in Counter(emap.values()).items() if n > 1),
    }

    def target(m):
        return emap.get(m["pid"]) if m and m["pid"] else None

    tp, fp, fn, records = [], [], [], []
    confusion = {e: {p: 0 for p in OUTCOMES} for e in OUTCOMES}
    per_source = defaultdict(lambda: {"records": 0, "tp": 0, "fp": 0, "fn": 0, "expected_auto": 0,
                                      **{o: 0 for o in OUTCOMES}})
    sugg_total = sugg_right = 0
    for t, out, m in preds:
        exp, ref = t["expected_status"], t["source_ref"] or f"row {t['row_number']}"
        confusion[exp][out] += 1
        ps = per_source[t["source"]]
        ps["records"] += 1
        ps[out] += 1
        got = target(m)
        rec = {"source": t["source"], "ref": ref, "scenario": t.get("scenario", ""),
               "expected": exp, "predicted": out, "true_property": t["property_id"],
               "predicted_property": got, "challenges": t["matching_challenges"],
               "confidence": m["confidence"] if m else None, "reason": m["reason"] if m else None}
        if exp == "auto":
            ps["expected_auto"] += 1
        if out == "auto":
            if exp == "auto" and got == t["property_id"]:
                tp.append(rec)
                ps["tp"] += 1
            else:
                fp.append(rec)
                ps["fp"] += 1
        if exp == "auto" and not (out == "auto" and got == t["property_id"]):
            fn.append(rec)
            ps["fn"] += 1
        if out == "review" and m and m["pid"]:
            sugg_total += 1
            sugg_right += got == t["property_id"]
            rec["suggestion_correct"] = got == t["property_id"]
        records.append(rec)

    def prf(tp_, fp_, fn_):
        p, r = _ratio(tp_, tp_ + fp_), _ratio(tp_, tp_ + fn_)
        f1 = round(2 * p * r / (p + r), 4) if p and r else (0.0 if p is not None and r is not None else None)
        return {"precision": p, "recall": r, "f1": f1}

    total = len(preds)
    counts = Counter(out for _, out, _ in preds)
    linking = {"tp": len(tp), "fp": len(fp), "fn": len(fn), **prf(len(tp), len(fp), len(fn)),
               "records": total, "automatic": counts["auto"], "review": counts["review"],
               "unmatched": counts["unmatched"], "rejected": counts["rejected"],
               "automatic_coverage": _ratio(counts["auto"], total),
               "review_volume": _ratio(counts["review"], total),
               "unmatched_volume": _ratio(counts["unmatched"], total),
               "review_suggestions": sugg_total, "review_suggestions_correct": sugg_right,
               "outcome_accuracy": _ratio(sum(confusion[o][o] for o in OUTCOMES), total)}
    for ps in per_source.values():
        ps.update(prf(ps["tp"], ps["fp"], ps["fn"]))

    # Warning flags: (true property, flag type) pairs.
    truth_flags = {(f["property_id"], f["flag_type"]) for f in _read(key_dir / "flags.csv")}
    got_flags = {(emap.get(p.pid, p.pid), f[0]) for p in eng.props for f in p.flags}
    flag_tp = truth_flags & got_flags
    # A flag can only be raised once its records are linked. If a record of that property is
    # waiting in review without a suggested property, the miss is pending, not an engine error.
    pending_props = {rec["true_property"] for rec in records
                     if rec["predicted"] in ("review", "unmatched") and not rec["predicted_property"]}
    missed = truth_flags - got_flags
    flags = {"expected": len(truth_flags), "raised": len(got_flags), "correct": len(flag_tp),
             **prf(len(flag_tp), len(got_flags - truth_flags), len(missed)),
             "missed": sorted(list(m) for m in missed if m[0] not in pending_props),
             "pending_review": sorted(list(m) for m in missed if m[0] in pending_props),
             "spurious": sorted(map(list, got_flags - truth_flags))}

    # Loan de-duplication: records of one loan in both registries must become one loan, and
    # records of different loans must never be merged.
    charges = _read(key_dir / "charges.csv")
    loan_of = {}
    for c in charges:
        for src, col in (("CERSAI", "cersai_ref"), ("MCA21", "mca_ref")):
            if c[col]:
                loan_of[(src, c[col])] = c["charge_key"]
    pairs = [(c["cersai_ref"], c["mca_ref"]) for c in charges if c["cersai_ref"] and c["mca_ref"]]
    group_of = {}
    false_merges = []
    for p in eng.props:
        for i, g in enumerate(p.charges):
            refs = [(s, ch["ref"]) for s, ch in g["by_source"].items()]
            for r in refs:
                group_of[r] = (p.pid, i)
            loans = {loan_of.get(r) for r in refs}
            if len(refs) > 1 and len(loans) > 1:
                false_merges.append([f"{s} {ref}" for s, ref in refs])
    linked = [pr for pr in pairs if ("CERSAI", pr[0]) in group_of and ("MCA21", pr[1]) in group_of]
    merged = [pr for pr in linked if group_of[("CERSAI", pr[0])] == group_of[("MCA21", pr[1])]]
    dedupe = {"loans_in_both_registries": len(pairs), "both_records_linked": len(linked),
              "merged_correctly": len(merged), "false_merges": false_merges,
              "not_merged": [list(pr) for pr in linked if pr not in merged],
              "pending_review": [list(pr) for pr in pairs if pr not in linked]}

    # Scenarios: every record must reach its expected outcome (and the right property if
    # automatic), and the scenario's expected flags must be raised.
    flags_by_prop = defaultdict(set)
    for pid, ft in truth_flags:
        flags_by_prop[pid].add(ft)
    titles = {r["scenario"]: r["title"] for r in _read(data_dir / "demo" / "scenarios.csv")} \
        if (data_dir / "demo" / "scenarios.csv").exists() else {}
    scen = defaultdict(lambda: {"records": 0, "failures": [], "properties": set()})
    for rec in records:
        if not rec["scenario"]:
            continue
        s = scen[rec["scenario"]]
        s["records"] += 1
        if rec["true_property"] != "NONE":
            s["properties"].add(rec["true_property"])
        ok = rec["predicted"] == rec["expected"] and (
            rec["predicted"] != "auto" or rec["predicted_property"] == rec["true_property"])
        if not ok:
            s["failures"].append(f"{rec['source']} {rec['ref']}: expected {rec['expected']}, got {rec['predicted']}")
    scenarios = []
    for sid in sorted(scen, key=lambda x: int(x[1:]) if x[1:].isdigit() else 0):
        s = scen[sid]
        missing = sorted(f"{p}: {f}" for p in s["properties"] for f in flags_by_prop[p]
                         if (p, f) not in got_flags and p not in pending_props)
        scenarios.append({"scenario": sid, "title": titles.get(sid, ""), "records": s["records"],
                          "passed": not s["failures"] and not missing,
                          "failures": s["failures"] + [f"flag not raised: {m}" for m in missing]})

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "disclaimer": "Synthetic data only. These results do not measure real-world accuracy.",
        "dataset": str(data_dir), "dataset_hash": dataset_hash,
        "algorithm_version": E.ALGORITHM_VERSION, "config": config.as_dict(),
        "linking": linking, "confusion_matrix": confusion, "per_source": dict(sorted(per_source.items())),
        "clustering": clustering, "flags": flags, "dedupe": dedupe, "scenarios": scenarios,
        "scenarios_passed": sum(s["passed"] for s in scenarios), "scenarios_total": len(scenarios),
        "false_positives": fp, "false_negatives": fn,
        "rejections": [{"source": s, "row_number": n, **v} for (s, n), v in sorted(rejected.items())],
        "records": records,
    }


def _pct(x):
    return "n/a" if x is None else f"{100 * x:.1f}%"


def to_markdown(r: dict) -> str:
    L, k = [], r["linking"]
    L += ["# Matching evaluation", "",
          f"> **{r['disclaimer']}**", "",
          f"- Dataset: `{r['dataset']}` (hash `{r['dataset_hash']}`)",
          f"- Algorithm version: `{r['algorithm_version']}`; config hash `{r['config']['config_hash']}`",
          f"- Generated: {r['generated_at']}", "",
          "## Automatic linking", "",
          "| Metric | Value |", "|---|---|",
          f"| Records evaluated | {k['records']} |",
          f"| True positives | {k['tp']} |",
          f"| False positives (wrong or unsafe automatic links) | {k['fp']} |",
          f"| False negatives (expected automatic links not made) | {k['fn']} |",
          f"| Precision | {_pct(k['precision'])} |",
          f"| Recall | {_pct(k['recall'])} |",
          f"| F1 | {_pct(k['f1'])} |",
          f"| Automatic coverage | {_pct(k['automatic_coverage'])} ({k['automatic']}) |",
          f"| Sent to human review | {_pct(k['review_volume'])} ({k['review']}) |",
          f"| Unmatched | {_pct(k['unmatched_volume'])} ({k['unmatched']}) |",
          f"| Rejected by schema validation | {k['rejected']} |",
          f"| Review suggestions correct | {k['review_suggestions_correct']} of {k['review_suggestions']} |",
          f"| Outcome matches answer key | {_pct(k['outcome_accuracy'])} |", "",
          "## Confusion matrix (rows: expected, columns: engine)", "",
          "| expected \\ engine | " + " | ".join(OUTCOMES) + " |", "|---|" + "---|" * len(OUTCOMES)]
    for e in OUTCOMES:
        L.append(f"| **{e}** | " + " | ".join(str(r["confusion_matrix"][e][p]) for p in OUTCOMES) + " |")
    L += ["", "## By source", "", "| Source | Records | Auto | Review | Unmatched | Rejected | Precision | Recall | F1 |",
          "|---|---|---|---|---|---|---|---|---|"]
    for s, v in r["per_source"].items():
        L.append(f"| {s} | {v['records']} | {v['auto']} | {v['review']} | {v['unmatched']} | {v['rejected']} | "
                 f"{_pct(v['precision'])} | {_pct(v['recall'])} | {_pct(v['f1'])} |")
    c, f, d = r["clustering"], r["flags"], r["dedupe"]
    L += ["", "## Properties, warnings and loans", "",
          f"- Properties found: {c['true_properties_found']} of {c['true_properties']}; "
          f"clusters mixing properties: {len(c['clusters_mixing_properties'])}; properties split: {len(c['properties_split'])}",
          f"- Warning flags: {f['correct']} of {f['expected']} expected raised; {len(f['spurious'])} spurious; "
          f"{len(f['missed'])} missed by the engine; {len(f['pending_review'])} waiting on records held for review "
          f"(precision {_pct(f['precision'])}, recall {_pct(f['recall'])})",
          f"- Loans filed in both registries: {d['loans_in_both_registries']}; both records linked: "
          f"{d['both_records_linked']}; merged into one loan: {d['merged_correctly']}; false merges: "
          f"{len(d['false_merges'])}; waiting on review: {len(d['pending_review'])}"]
    for m in f["missed"]:
        L.append(f"  - missed flag: {m[0]} {m[1]}")
    for m in f["pending_review"]:
        L.append(f"  - flag pending review of its records: {m[0]} {m[1]}")
    for m in f["spurious"]:
        L.append(f"  - spurious flag: {m[0]} {m[1]}")
    L += ["", f"## Scenarios: {r['scenarios_passed']} of {r['scenarios_total']} passed", "",
          "| Scenario | Title | Records | Result |", "|---|---|---|---|"]
    for s in r["scenarios"]:
        res = "pass" if s["passed"] else "FAIL: " + "; ".join(s["failures"])
        L.append(f"| {s['scenario']} | {s['title']} | {s['records']} | {res} |")
    for title, rows in (("False positives", r["false_positives"]), ("False negatives", r["false_negatives"])):
        L += ["", f"## {title} ({len(rows)})", ""]
        if not rows:
            L.append("None.")
        else:
            L += ["| Source | Record | Expected | Engine | True property | Engine property | Reason |", "|---|---|---|---|---|---|---|"]
            for x in rows:
                L.append(f"| {x['source']} | {x['ref']} | {x['expected']} | {x['predicted']} | {x['true_property']} | "
                         f"{x['predicted_property'] or ''} | {x['reason'] or ''} |")
    L += ["", f"## Rejected records ({len(r['rejections'])})", ""]
    for x in r["rejections"]:
        L.append(f"- {x['source']} row {x['row_number']}: {'; '.join(x['reasons'])}")
    L += ["", "## Records sent to review or left unmatched", "",
          "| Source | Record | Scenario | Expected | Engine | Suggestion correct | Reason |", "|---|---|---|---|---|---|---|"]
    for x in r["records"]:
        if x["predicted"] in ("review", "unmatched"):
            sc = {True: "yes", False: "no"}.get(x.get("suggestion_correct"), "no suggestion")
            L.append(f"| {x['source']} | {x['ref']} | {x['scenario']} | {x['expected']} | {x['predicted']} | {sc} | {x['reason']} |")
    return "\n".join(L) + "\n"


def write_reports(result: dict, out_dir: str | Path) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    j, m = out / "evaluation.json", out / "evaluation.md"
    j.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    m.write_text(to_markdown(result), encoding="utf-8")
    return j, m


def summary_lines(r: dict) -> list[str]:
    k = r["linking"]
    return [
        r["disclaimer"],
        f"Algorithm {r['algorithm_version']}, config {r['config']['config_hash']}, dataset {r['dataset_hash']}",
        f"Records {k['records']}: automatic {k['automatic']}, review {k['review']}, unmatched {k['unmatched']}, "
        f"rejected {k['rejected']}",
        f"Precision {_pct(k['precision'])}  Recall {_pct(k['recall'])}  F1 {_pct(k['f1'])}  "
        f"(TP {k['tp']}, FP {k['fp']}, FN {k['fn']})",
        f"Automatic coverage {_pct(k['automatic_coverage'])}; review {_pct(k['review_volume'])}; "
        f"unmatched {_pct(k['unmatched_volume'])}",
        f"Flags {r['flags']['correct']}/{r['flags']['expected']} (spurious {len(r['flags']['spurious'])}, "
        f"missed {len(r['flags']['missed'])}, pending review {len(r['flags']['pending_review'])}); "
        f"loans merged {r['dedupe']['merged_correctly']}/{r['dedupe']['both_records_linked']} linked pairs "
        f"(false merges {len(r['dedupe']['false_merges'])}, pending review {len(r['dedupe']['pending_review'])})",
        f"Scenarios passed {r['scenarios_passed']}/{r['scenarios_total']}",
    ]
