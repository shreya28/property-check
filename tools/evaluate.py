#!/usr/bin/env python3
"""
Score the matching engine against the dataset's answer key.

Usage:  python3 evaluate.py <data_dir> [--verbose]

The engine never sees answer_key/. This script builds the engine from sources/
only, then compares its output with the answer key:
  - property clustering (did records about one property end up together?)
  - link precision and recall for records that should auto-link
  - routing: records that should go to review or stay unmatched
  - warning flags
  - the scripted demo queries
"""
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

from property_check.matching import engine as E


def read(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def pct(a, b):
    return f"{100 * a / b:5.1f}%  ({a}/{b})" if b else "  n/a"


def main(argv):
    data = Path(argv[1])
    verbose = "--verbose" in argv
    eng = E.build(data)
    truth = {(r["source"], r["source_ref"]): r for r in read(data / "answer_key" / "matches.csv")}
    got = {(m["source"], m["ref"]): m for m in eng.matches}

    # Map each engine property to a true property by majority vote of its ownership records.
    votes = defaultdict(Counter)
    for m in eng.matches:
        if m["source"] in ("DORIS", "DLRC") and m["pid"]:
            votes[m["pid"]][truth[(m["source"], m["ref"])]["property_id"]] += 1
    emap = {pid: c.most_common(1)[0][0] for pid, c in votes.items()}
    impure = [pid for pid, c in votes.items() if len(c) > 1]
    split = [t for t, n in Counter(emap.values()).items() if n > 1]
    true_props = {r["property_id"] for r in truth.values() if r["property_id"] != "NONE"}

    print("Property clustering")
    print(f"  true properties found       {pct(len(set(emap.values())), len(true_props))}")
    print(f"  clusters mixing properties  {len(impure)}")
    print(f"  properties split in two     {len(split)}")

    auto_pred = [k for k, m in got.items() if m["status"] == "auto"]
    correct = [k for k in auto_pred if emap.get(got[k]["pid"]) == truth[k]["property_id"]]
    should_auto = [k for k, r in truth.items() if r["expected_status"] == "auto"]
    found = [k for k in should_auto if got.get(k, {}).get("status") == "auto"
             and emap.get(got[k]["pid"]) == truth[k]["property_id"]]
    held = [k for k, r in truth.items() if r["expected_status"] != "auto"]
    held_ok = [k for k in held if got.get(k, {}).get("status") != "auto"]
    review_right = [k for k in held if truth[k]["expected_status"] == "review"
                    and emap.get(got.get(k, {}).get("pid")) == truth[k]["property_id"]]

    print("\nRecord linking")
    print(f"  auto-link precision         {pct(len(correct), len(auto_pred))}")
    print(f"  auto-link recall            {pct(len(found), len(should_auto))}")
    print(f"  kept out of auto-linking    {pct(len(held_ok), len(held))}   (review / unmatched records)")
    print(f"  review with right guess     {pct(len(review_right), sum(1 for k in held if truth[k]['expected_status'] == 'review'))}")
    by_source = defaultdict(lambda: [0, 0])
    for k in should_auto:
        by_source[k[0]][1] += 1
        by_source[k[0]][0] += k in found
    for s, (a, b) in sorted(by_source.items()):
        print(f"    {s:<7} recall            {pct(a, b)}")

    wrong = [k for k in auto_pred if k not in correct]
    missed = [k for k in should_auto if k not in found]
    leaked = [k for k in held if k not in held_ok]
    if wrong or missed or leaked:
        print("\n  Errors (first 12 of each):")
        for label, keys in (("WRONG LINK", wrong), ("MISSED", missed), ("SHOULD NOT AUTO", leaked)):
            for k in keys[:12]:
                m = got.get(k, {})
                print(f"    {label:<15} {k[0]:<6} {k[1]:<22} truth={truth[k]['property_id']:<9} "
                      f"engine={emap.get(m.get('pid'), m.get('pid'))!s:<9} {m.get('status', '-'):<9} "
                      f"[{truth[k]['matching_challenges']}] {m.get('reason', '') if verbose else ''}")

    tflags = {(r["property_id"], r["flag_type"]) for r in read(data / "answer_key" / "flags.csv")}
    eflags = {(emap.get(p.pid, p.pid), f[0]) for p in eng.props for f in p.flags}
    tp = tflags & eflags
    print("\nWarnings")
    print(f"  precision                   {pct(len(tp), len(eflags))}")
    print(f"  recall                      {pct(len(tp), len(tflags))}")
    for k in sorted(eflags - tflags):
        print(f"    FALSE ALARM  {k[0]}  {k[1]}")
    for k in sorted(tflags - eflags):
        print(f"    MISSED       {k[0]}  {k[1]}")

    print("\nDemo queries")
    passed = 0
    for q in read(data / "demo" / "demo_queries.csv"):
        hits = [emap.get(p.pid, p.pid) for p in eng.search(q["search_input"])]
        expected = set(q["expected_property_ids"].split(";"))
        ok = expected <= set(hits)
        passed += ok
        extra = [h for h in hits if h not in expected]
        print(f"  {'PASS' if ok else 'FAIL'}  {q['search_input']:<28} expected {','.join(sorted(expected)):<20} "
              f"got {','.join(hits) or '-'}" + (f"  (+{len(extra)} other matches)" if extra and ok else ""))
    print(f"  {passed}/{len(read(data / 'demo' / 'demo_queries.csv'))} passed")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv)
