"""
Matching engine for Property Check.

Pipeline
  1. Anchor properties from the ownership sources (DLRC first, then DORIS).
     Rural parcels are keyed by village + khasra; urban ones by house number
     + locality tokens + PIN.
  2. Link each loan record (CERSAI, MCA21) to a property, scoring address
     similarity and whether the borrower owned that property when the loan
     was created. Each link is 'auto', 'review' or 'unmatched'.
  3. Deduplicate loans that appear in both CERSAI and MCA21.
  4. Raise warnings: owner_mismatch, partial_khasra_sale, sale_with_active_charge,
     multiple_active_charges, charge_amount_mismatch, charge_only_in_mca21.

Entry points
  build_from_rows(rows_by_source)  used by the ingestion pipeline (rows come from the database)
  build(data_dir)                  convenience for tools: reads data_dir/sources/*.csv

The engine is pure Python with no I/O of its own beyond build(); the database
layer lives in property_check.pipeline.
"""
import csv
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import normalise as N

CERSAI_START = date(2011, 3, 31)
TRANSFER_DEEDS = {"SALE DEED", "CONVEYANCE DEED", "GIFT DEED"}

# Thresholds. Tune these with evaluate.py, not by eye.
ADDR_OK = 0.50      # address similarity needed to trust a link
NAME_OK = 0.70      # borrower-vs-owner similarity needed for an auto link
NAME_STRONG = 0.85  # needed when the address is too vague to help
SAME_CHARGE_DAYS = 31


# ------------------------------------------------------------------ data model
@dataclass
class Party:
    raw: str
    kind: str  # person | company | authority
    tokens: list = field(default_factory=list)
    key: str = ""
    father: list = None


def parse_party(raw, force_company=False):
    s = (raw or "").strip()
    if "DEVELOPMENT AUTHORITY" in s.upper():
        return Party(s, "authority", key=N.company_key(s))
    if force_company or N.is_company(s):
        return Party(s, "company", key=N.company_key(s))
    name, father = N.split_relation(s)
    return Party(s, "person", tokens=N.name_tokens(name), father=N.name_tokens(father) if father else None)


def party_score(a, b):
    if a.kind != b.kind:
        return 0.0
    if a.kind == "person":
        s = N.name_score(a.tokens, b.tokens)
        if s and a.father and b.father:  # father's name, where both sides have it, separates namesakes
            s = 0.8 * s + 0.2 * N.name_score(a.father, b.father)
        return s
    r = N.sim(a.key, b.key)
    return r if r >= 0.9 else 0.0


@dataclass
class Prop:
    pid: str
    kind: str  # urban | rural
    display: str
    house: str = None
    loc: frozenset = frozenset()
    pin: str = None
    village: str = None
    khasra: str = None
    deeds: list = field(default_factory=list)
    ror: list = field(default_factory=list)
    links: list = field(default_factory=list)     # loan records linked to this property
    charges: list = field(default_factory=list)   # deduplicated loans
    flags: list = field(default_factory=list)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ------------------------------------------------------------------ engine
class Engine:
    def __init__(self):
        self.props = []
        self.by_house = defaultdict(list)
        self.by_khasra = {}
        self.matches = []      # one entry per source record
        self.match_index = {}  # (source, ref) -> match entry
        self.charge_index = {} # (source, ref) -> loan record, linked or not
        self.by_pid = {}
        self.cin_to_key = {}

    # ---------- bookkeeping
    def _new(self, **kw):
        p = Prop(pid=f"EP-{len(self.props) + 1:04d}", **kw)
        self.props.append(p)
        self.by_pid[p.pid] = p
        return p

    def _match(self, source, ref, prop, status, confidence, reason):
        entry = {"source": source, "ref": ref, "pid": prop.pid if prop else None,
                 "status": status, "confidence": round(confidence, 3), "reason": reason}
        self.matches.append(entry)
        self.match_index[(source, ref)] = entry

    # ---------- property lookup
    def rural_prop(self, village, khasra, create):
        p = self.by_khasra.get((village, khasra))
        if p is None and create:
            p = self._new(kind="rural", village=village, khasra=khasra,
                          display=f"Khasra {khasra}, Village {village.title()}")
            self.by_khasra[(village, khasra)] = p
        return p

    def urban_candidates(self, house, loc, pin):
        out = []
        for p in self.by_house.get(house, []):
            score = N.jaccard(loc, p.loc) + (0.2 if pin and p.pin == pin else 0.0)
            out.append((min(1.0, score), p))
        return sorted(out, key=lambda x: -x[0])

    def urban_prop(self, house, loc, pin, raw):
        cands = self.urban_candidates(house, loc, pin)
        if cands and cands[0][0] >= ADDR_OK:
            score, p = cands[0]
            p.pin = p.pin or pin
            return p, score
        p = self._new(kind="urban", house=house, loc=loc, pin=pin, display=raw)
        self.by_house[house].append(p)
        return p, 1.0

    # ---------- ownership timeline
    def owners_at(self, p, when):
        transfers = [d for d in p.deeds if d["type"] in TRANSFER_DEEDS]
        before = [d for d in transfers if d["date"] <= when]
        if before:
            last = before[-1]
            if last["partial"]:
                return self.owners_at(p, last["date"] - timedelta(days=1)) + last["buyers"]
            return last["buyers"]
        if transfers:
            return transfers[0]["sellers"] + [r["owner"] for r in p.ror]
        return [r["owner"] for r in p.ror]

    def current_owners(self, p):
        return self.owners_at(p, date.today())

    def all_parties(self, p):
        out = [r["owner"] for r in p.ror]
        for d in p.deeds:
            out += d["sellers"] + d["buyers"]
        return out

    def borrower_score(self, p, borrower, created):
        at = self.owners_at(p, created) if created else []
        s_at = max((party_score(borrower, o) for o in at), default=0.0)
        s_any = max((party_score(borrower, o) for o in self.all_parties(p)), default=0.0) * 0.85
        return max(s_at, s_any)

    # ---------- step 1: ownership sources
    def load_dlrc(self, rows):
        for r in rows:
            p = self.rural_prop(r["village"].strip().upper(), N.norm_khasra(r["khasra_no"]), create=True)
            p.ror.append({"ref": r["record_id"], "owner": parse_party(r["owner_name"]), "share": r["share"],
                          "area": r["area_bigha_biswa"],
                          "mutation_date": N.parse_date(r["mutation_date"], "%d-%m-%Y")})
            self._match("DLRC", r["record_id"], p, "auto", 1.0, "exact village + khasra")

    def load_doris(self, rows):
        for r in rows:
            ref, desc = r["registration_no"], r["property_description"]
            rural = N.parse_rural(desc)
            if rural and rural[0]:
                p, conf, partial, why = self.rural_prop(rural[0], rural[1], create=True), 1.0, rural[2], "village + khasra"
            else:
                house, loc, pin = N.parse_urban(desc)
                if not house:
                    self._match("DORIS", ref, None, "review", 0.0, "no house or plot number in description")
                    continue
                p, conf = self.urban_prop(house, loc, pin, desc)
                partial, why = False, f"house {house} + locality similarity {conf:.2f}"
            p.deeds.append({
                "ref": ref, "date": N.parse_date(r["registration_date"], "%d/%m/%Y"),
                "type": r["deed_type"].strip().upper(), "raw_type": r["deed_type"],
                "sellers": [parse_party(x) for x in r["first_party"].split(";") if x.strip()],
                "buyers": [parse_party(x) for x in r["second_party"].split(";") if x.strip()],
                "partial": partial, "consideration": N.parse_amount(r["consideration_inr"])})
            self._match("DORIS", ref, p, "auto", conf, why)
        for p in self.props:
            p.deeds.sort(key=lambda d: d["date"])

    # ---------- step 2: loan sources
    def link_charge(self, ch, address):
        ch["status"], ch["candidates"] = "unmatched", []
        self.charge_index[(ch["source"], ch["ref"])] = ch
        vague = False
        if address:
            rural = N.parse_rural(address)
            if rural and rural[0]:
                p = self.rural_prop(rural[0], rural[1], create=False)
                cands = [(1.0, p)] if p else []
            else:
                house, loc, pin = N.parse_urban(address)
                if house:
                    cands = self.urban_candidates(house, loc, pin)
                else:  # e.g. "SAKET, NEW DELHI": locality only
                    vague = True
                    cands = [(0.3, p) for p in self.props if p.kind == "urban" and N.jaccard(loc, p.loc) >= 0.6]
        else:  # no address (MCA21 index without particulars): what did the borrower own on that date?
            vague = True
            cands = [(0.0, p) for p in self.props
                     if any(party_score(ch["borrower"], o) >= 0.9 for o in self.owners_at(p, ch["created"]))]
            same_loan = [c for c in cands if any(self._same_loan(ch, other) for other in c[1].links)]
            if len(same_loan) == 1:  # the same loan is already linked from the other registry
                cands = same_loan

        scored = sorted(((a, self.borrower_score(p, ch["borrower"], ch["created"]), p) for a, p in cands),
                        key=lambda x: -(0.6 * x[0] + 0.4 * x[1]))
        if not scored:
            return self._match(ch["source"], ch["ref"], None, "unmatched", 0.0, "no property with this address")
        addr, name, p = scored[0]
        conf = 0.6 * addr + 0.4 * name
        if not vague and addr >= ADDR_OK and name >= NAME_OK:
            status, why = "auto", f"address {addr:.2f}, borrower owned it ({name:.2f})"
        elif not vague and addr >= ADDR_OK:
            status, why = "review", f"address matches ({addr:.2f}) but borrower is not a known owner ({name:.2f})"
        elif vague:
            strong = [x for x in scored if x[1] >= NAME_STRONG]
            if not strong:
                return self._match(ch["source"], ch["ref"], None, "unmatched", conf,
                                   "address too vague and no owner matches the borrower")
            if len(strong) > 1:  # don't guess: leave it for a person to pick
                ch["candidates"] = [x[2].pid for x in strong[:5]]
                return self._match(ch["source"], ch["ref"], None, "review", conf,
                                   f"{len(strong)} properties fit equally well: "
                                   + ", ".join(x[2].pid for x in strong[:5]))
            addr, name, p = strong[0]
            status = "review"
            why = ("same loan found in the other registry" if address is None and p.links
                   else "address too vague; borrower matches an owner here")
        else:
            return self._match(ch["source"], ch["ref"], None, "unmatched", conf,
                               f"closest address only {addr:.2f} similar")
        ch["status"] = status
        p.links.append(ch)
        self._match(ch["source"], ch["ref"], p, status, conf, why)

    def load_cersai(self, rows):
        for r in rows:
            closed = r["status"].strip().upper() != "ACTIVE"
            self.link_charge({
                "source": "CERSAI", "ref": r["security_interest_id"],
                "borrower": parse_party(r["borrower_name"], force_company=r["borrower_type"] == "Company"),
                "lender": N.lender_key(r["secured_creditor"]), "amount": N.parse_amount(r["amount_secured_inr"]),
                "created": N.parse_date(r["date_of_creation"], "%d-%b-%Y"),
                "satisfied": N.parse_date(r["date_of_satisfaction"], "%d-%b-%Y") if closed else None,
            }, r["asset_address"])

    def load_mca(self, rows):
        for r in rows:
            borrower = parse_party(r["company_name"], force_company=True)
            self.cin_to_key[r["cin"].strip().upper()] = borrower.key
            closed = r["status"].strip().upper() != "OPEN"
            self.link_charge({
                "source": "MCA21", "ref": r["charge_id"], "borrower": borrower, "cin": r["cin"],
                "lender": N.lender_key(r["charge_holder"]), "amount": N.parse_amount(r["amount_inr"]),
                "created": N.parse_date(r["date_of_creation"], "%d/%m/%Y"),
                "satisfied": N.parse_date(r["date_of_satisfaction"], "%d/%m/%Y") if closed else None,
            }, r["property_particulars"].strip() or None)

    # ---------- step 3: one loan, two registries
    @staticmethod
    def _same_loan(a, b):
        return (a["source"] != b.get("source")
                and party_score(a["borrower"], b["borrower"]) >= 0.9
                and abs((a["created"] - b["created"]).days) <= SAME_CHARGE_DAYS
                and N.sim(a["lender"], b["lender"]) >= 0.8)

    def dedupe(self, p):
        groups = []
        for ch in sorted(p.links, key=lambda c: c["created"] or date.min):
            for g in groups:
                if ch["source"] not in g["by_source"] and self._same_loan(ch, g):
                    g["by_source"][ch["source"]] = ch
                    break
            else:
                groups.append({"borrower": ch["borrower"], "lender": ch["lender"], "created": ch["created"],
                               "by_source": {ch["source"]: ch}})
        for g in groups:
            recs = list(g["by_source"].values())
            sats = [c["satisfied"] for c in recs]
            g["satisfied"] = None if any(s is None for s in sats) else max(sats)
            g["active"] = g["satisfied"] is None
            g["status"] = "auto" if all(c["status"] == "auto" for c in recs) else "review"
            g["amounts"] = {c["source"]: c["amount"] for c in recs}
        p.charges = groups

    # ---------- reviewer decisions
    def refresh(self, p):
        """Recompute a property's deduplicated loans and warnings after its links change."""
        p.flags = []
        self.dedupe(p)
        self.raise_flags(p)

    def apply_decision(self, source, ref, decision, pid=None):
        """
        Apply a reviewer's decision to a loan record.
          confirm  link it to `pid` (or to the engine's suggestion if pid is None)
          reject   detach it; it will not appear in any report
          reopen   undo any earlier decision and restore the engine's original result
        Returns the updated match entry. Raises ValueError for anything invalid.
        """
        key = (source, ref)
        ch, m = self.charge_index.get(key), self.match_index.get(key)
        if ch is None or m is None:
            raise ValueError("Only CERSAI and MCA21 records can be resolved in the review queue.")
        current = self.by_pid.get(m["pid"]) if m["pid"] else None
        touched = set()

        def detach():
            if current is not None and ch in current.links:
                current.links.remove(ch)
                touched.add(current.pid)

        if decision == "reopen":
            original = m.pop("original", None)
            if original is None:
                raise ValueError("This record has no decision to undo.")
            detach()
            m.update(original)
            m.pop("rejected_pid", None)
            if original["pid"]:  # it was linked (as a suggestion) before anyone decided
                ch["status"] = original["status"]
                self.by_pid[original["pid"]].links.append(ch)
                touched.add(original["pid"])
            else:
                ch["status"] = "unmatched"
        elif decision in ("confirm", "reject"):
            if m["status"] == "auto" and "original" not in m:
                raise ValueError("This record was linked automatically and is not in the review queue.")
            target = None
            if decision == "confirm":  # validate before changing any state
                target = self.by_pid.get(pid) if pid else current
                if target is None:
                    raise ValueError("Choose which property this record belongs to." if not pid
                                     else f"No property with ID {pid}.")
            m.setdefault("original", {k: m[k] for k in ("pid", "status", "reason", "confidence")})
            if decision == "confirm":
                detach()
                ch["status"] = "auto"
                target.links.append(ch)
                touched.add(target.pid)
                m.update(pid=target.pid, status="confirmed", confidence=1.0, reason="confirmed by a reviewer")
                m.pop("rejected_pid", None)
            else:
                detach()
                ch["status"] = "rejected"
                m["rejected_pid"] = m["pid"]
                m.update(pid=None, status="rejected", reason="rejected by a reviewer")
        else:
            raise ValueError("Decision must be confirm, reject or reopen.")
        for t in touched:
            self.refresh(self.by_pid[t])
        return m

    # ---------- step 4: warnings
    def raise_flags(self, p):
        names = lambda parties: ", ".join(x.raw for x in parties)
        if p.kind == "rural" and p.ror:
            mutated_on = max((r["mutation_date"] for r in p.ror if r["mutation_date"]), default=date.min)
            ror_owners = [r["owner"] for r in p.ror]
            later = [d for d in p.deeds if d["type"] in TRANSFER_DEEDS and d["date"] > mutated_on]
            if later:
                d = later[-1]
                if d["partial"]:
                    p.flags.append(("partial_khasra_sale", "high",
                                    f"Plot sold out of the khasra by {d['ref']} ({d['date']}); "
                                    f"DLRC still records {names(ror_owners)} for the whole khasra"))
                elif max(party_score(b, o) for b in d["buyers"] for o in ror_owners) < NAME_OK:
                    p.flags.append(("owner_mismatch", "high",
                                    f"{d['ref']} ({d['date']}) transferred to {names(d['buyers'])}; "
                                    f"DLRC still records {names(ror_owners)}"))
        active = [g for g in p.charges if g["active"]]
        if len(active) > 1:
            p.flags.append(("multiple_active_charges", "medium",
                            f"{len(active)} active loans: " + ", ".join(g["lender"].title() for g in active)))
        for d in p.deeds:
            if d["type"] not in TRANSFER_DEEDS:
                continue
            for g in p.charges:
                open_at_sale = g["created"] <= d["date"] and (g["satisfied"] is None or g["satisfied"] > d["date"])
                if open_at_sale and any(party_score(g["borrower"], s) >= NAME_OK for s in d["sellers"]):
                    p.flags.append(("sale_with_active_charge", "high",
                                    f"{g['borrower'].raw} transferred the property by {d['ref']} on {d['date']} "
                                    f"while a {g['lender'].title()} loan from {g['created']} was unsatisfied"))
        for g in p.charges:
            a = g["amounts"]
            if "CERSAI" in a and "MCA21" in a and a["CERSAI"] != a["MCA21"]:
                p.flags.append(("charge_amount_mismatch", "medium",
                                f"{g['lender'].title()} loan: CERSAI Rs {N.inr(a['CERSAI'])} vs "
                                f"MCA21 Rs {N.inr(a['MCA21'])}"))
            if set(a) == {"MCA21"} and (g["satisfied"] is None or g["satisfied"] > CERSAI_START):
                p.flags.append(("charge_only_in_mca21", "info",
                                f"{g['lender'].title()} loan is filed with MCA21 but not CERSAI"))

    # ---------- search and report
    def search(self, query):
        q = query.strip()
        Q = q.upper()
        if re.fullmatch(r"\d{4}/SR-[IVX]+/\d+/\d+", Q):
            return [p for p in self.props if any(d["ref"] == Q for d in p.deeds)]
        if re.fullmatch(r"[UL]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}", Q):
            key = self.cin_to_key.get(Q)
            return self._owned_by(Party(q, "company", key=key)) if key else []
        if "//" in Q or "KHASRA" in Q:
            khasra = N.norm_khasra(Q)
            for word in re.findall(r"[A-Z]+", Q):
                if (word, khasra) in self.by_khasra:
                    return [self.by_khasra[(word, khasra)]]
            return []
        house, loc, pin = N.parse_urban(q)
        if house:
            cands = self.urban_candidates(house, loc, pin)
            return [cands[0][1]] if cands and cands[0][0] >= ADDR_OK else []
        hits = self._owned_by(parse_party(q))
        return hits or self._owned_by(Party(q, "company", key=N.company_key(q)))

    def _owned_by(self, party):
        scored = []
        for p in self.props:
            owners = (self.current_owners(p) + [r["owner"] for r in p.ror]
                      + [c["borrower"] for c in p.links if c["status"] == "auto"])
            s = max((party_score(party, o) for o in owners), default=0.0)
            if s >= NAME_STRONG:
                scored.append((s, p))
        return [p for _, p in sorted(scored, key=lambda x: -x[0])]

    def report(self, p):
        L = [f"{p.pid}  {p.display}  [{p.kind}]"]
        owners = self.current_owners(p)
        L.append("Current owner(s): " + (", ".join(o.raw for o in owners) or "unknown"))
        if p.ror:
            L.append("Per DLRC record of rights: " + ", ".join(f"{r['owner'].raw} ({r['share']})" for r in p.ror)
                     + f"; area {p.ror[0]['area']} bigha-biswa")
        if p.deeds:
            L.append("Chain of title (DORIS):")
            for d in p.deeds:
                L.append(f"  {d['date']}  {d['raw_type']:<15} {d['ref']:<22} "
                         f"{', '.join(x.raw for x in d['sellers'])} -> {', '.join(x.raw for x in d['buyers'])}"
                         f"  Rs {N.inr(d['consideration'])}" + ("  [part of khasra]" if d["partial"] else ""))
        L.append("Loans and charges:" if p.charges else "Loans and charges: none found")
        for g in p.charges:
            amt = " / ".join(f"{s} Rs {N.inr(a)}" for s, a in g["amounts"].items())
            state = "ACTIVE" if g["active"] else f"closed {g['satisfied']}"
            refs = ", ".join(f"{s} {c['ref']}" for s, c in g["by_source"].items())
            L.append(f"  {state:<17} {g['lender'].title():<28} {amt}  from {g['created']}  [{refs}]"
                     + ("  (needs review)" if g["status"] == "review" else ""))
        L.append("Warnings:" if p.flags else "Warnings: none")
        for f, sev, detail in p.flags:
            L.append(f"  [{sev.upper()}] {f}: {detail}")
        return "\n".join(L)

    # ---------- output
    def write(self, out):
        out.mkdir(parents=True, exist_ok=True)

        def dump(name, rows, fields):
            with open(out / name, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields)
                w.writeheader()
                w.writerows(rows)

        dump("matches.csv", [{"source": m["source"], "source_ref": m["ref"], "engine_property_id": m["pid"] or "",
                              "status": m["status"], "confidence": m["confidence"], "reason": m["reason"]}
                             for m in self.matches],
             ["source", "source_ref", "engine_property_id", "status", "confidence", "reason"])
        dump("properties.csv", [{"engine_property_id": p.pid, "kind": p.kind, "address": p.display,
                                 "current_owners": "; ".join(o.raw for o in self.current_owners(p)),
                                 "deeds": len(p.deeds), "active_loans": sum(g["active"] for g in p.charges),
                                 "flags": "|".join(sorted({f[0] for f in p.flags}))} for p in self.props],
             ["engine_property_id", "kind", "address", "current_owners", "deeds", "active_loans", "flags"])
        dump("charges.csv", [{"engine_property_id": p.pid, "borrower": g["borrower"].raw, "lender": g["lender"],
                              "created": g["created"], "satisfied": g["satisfied"] or "", "active": g["active"],
                              "cersai_ref": g["by_source"].get("CERSAI", {}).get("ref", ""),
                              "mca21_ref": g["by_source"].get("MCA21", {}).get("ref", ""),
                              "amounts": "; ".join(f"{s}={a}" for s, a in g["amounts"].items()),
                              "status": g["status"]} for p in self.props for g in p.charges],
             ["engine_property_id", "borrower", "lender", "created", "satisfied", "active",
              "cersai_ref", "mca21_ref", "amounts", "status"])
        dump("flags.csv", [{"engine_property_id": p.pid, "flag_type": f, "severity": s, "detail": d}
                           for p in self.props for f, s, d in p.flags],
             ["engine_property_id", "flag_type", "severity", "detail"])


SOURCE_FILES = {"DLRC": "dlrc_ror.csv", "DORIS": "doris_deeds.csv",
                "CERSAI": "cersai_search.csv", "MCA21": "mca21_charges.csv"}
SOURCE_KEYS = {"DLRC": "record_id", "DORIS": "registration_no",
               "CERSAI": "security_interest_id", "MCA21": "charge_id"}


def match_key(p):
    """A stable identity for a property across rebuilds, independent of load order."""
    if p.kind == "rural":
        return f"R|{p.village}|{p.khasra}"
    return f"U|{p.house}|{' '.join(sorted(p.loc))}"


def build_from_rows(rows_by_source):
    """
    Build the engine from source rows: {"DLRC": [row, ...], "DORIS": [...], ...}.
    Ownership sources load first so loans have properties to attach to. Rows are
    sorted by their source reference so the result never depends on input order.
    """
    e = Engine()
    ordered = {s: sorted(rows_by_source.get(s, []), key=lambda r: r[SOURCE_KEYS[s]]) for s in SOURCE_FILES}
    e.load_dlrc(ordered["DLRC"])
    e.load_doris(ordered["DORIS"])
    e.load_cersai(ordered["CERSAI"])
    e.load_mca(ordered["MCA21"])
    for p in e.props:
        e.refresh(p)
    return e


def build(data_dir):
    src = Path(data_dir) / "sources"
    return build_from_rows({s: read_csv(src / f) for s, f in SOURCE_FILES.items()})
