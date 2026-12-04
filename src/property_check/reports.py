"""Turns engine objects into the JSON the API serves. Pure functions, no database access."""
from .matching import engine as E


def summary(eng, p, public_id: str) -> dict:
    sev = [f[1] for f in p.flags]
    return {"pid": public_id, "kind": p.kind, "address": p.display,
            "owners": [o.raw for o in eng.current_owners(p)],
            "active_loans": sum(1 for g in p.charges if g["active"]),
            "warnings": {"high": sev.count("high"), "medium": sev.count("medium"), "info": sev.count("info")}}


def detail(eng, p, public_id: str, matches: list[dict]) -> dict:
    loans = [{"lender": g["lender"].title(), "borrower": g["borrower"].raw, "active": g["active"],
              "created": str(g["created"]), "satisfied": str(g["satisfied"]) if g["satisfied"] else None,
              "amounts": g["amounts"], "refs": {s: c["ref"] for s, c in g["by_source"].items()},
              "needs_review": g["status"] == "review"} for g in p.charges]
    transfers = [d for d in p.deeds if d["type"] in E.TRANSFER_DEEDS]
    out = summary(eng, p, public_id)
    out.update({
        "village": p.village.title() if p.village else None,
        "khasra": p.khasra,
        "area_bigha_biswa": p.ror[0]["area"] if p.ror else None,
        "dlrc_owners": [{"name": r["owner"].raw, "share": r["share"],
                         "mutation_date": str(r["mutation_date"]) if r["mutation_date"] else None} for r in p.ror],
        "deeds": [{"date": str(d["date"]), "type": d["raw_type"], "ref": d["ref"],
                   "sellers": [x.raw for x in d["sellers"]], "buyers": [x.raw for x in d["buyers"]],
                   "consideration": d["consideration"], "partial": d["partial"]} for d in p.deeds],
        "loans": loans,
        "active_loan_total": sum(max(l["amounts"].values()) for l in loans if l["active"]),
        "last_transfer": str(transfers[-1]["date"]) if transfers else None,
        "flags": [{"type": f, "severity": s, "detail": d} for f, s, d in p.flags],
        "sources": [{"source": m["source"], "ref": m["ref"], "status": m["status"],
                     "confidence": m["confidence"], "reason": m["reason"], "evidence": m.get("evidence")}
                    for m in matches],
    })
    return out
