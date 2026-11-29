"""Search against the database. Fuzzy name matching uses pg_trgm to shortlist, then the engine's name rules to decide."""
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .matching import normalise as N
from .matching.engine import ADDR_OK, NAME_STRONG, Party, parse_party, party_score
from .models import CompanyCin, Property, PropertyParty, RecordLink

REG_NO = re.compile(r"\d{4}/SR-[IVX]+/\d+/\d+")
CIN = re.compile(r"[UL]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}")
MAX_RESULTS = 25


def classify(q: str) -> str:
    Q = q.strip().upper()
    if REG_NO.fullmatch(Q):
        return "registration_no"
    if CIN.fullmatch(Q):
        return "cin"
    if "//" in Q or "KHASRA" in Q:
        return "khasra"
    if N.parse_urban(q)[0]:
        return "address"
    return "name"


def _current(db: Session, ids) -> list[Property]:
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    rows = {p.id: p for p in db.scalars(select(Property).where(Property.id.in_(ids), Property.is_current))}
    return [rows[i] for i in ids if i in rows][:MAX_RESULTS]


def _by_company(db: Session, key: str) -> list[Property]:
    if not key:
        return []
    ids = db.scalars(select(PropertyParty.property_id).where(
        PropertyParty.kind == "company", PropertyParty.party_key == key,
        PropertyParty.role.in_(("owner", "ror_owner"))))
    return _current(db, ids)


def _by_person(db: Session, party: Party) -> list[Property]:
    if not party.tokens:
        return []
    phon = " ".join(N.phonetic(t) for t in party.tokens)
    sim = func.similarity(PropertyParty.name_phonetic, phon)
    rows = db.execute(select(PropertyParty.property_id, PropertyParty.raw, sim)
                      .where(PropertyParty.kind == "person", sim > 0.2)
                      .order_by(sim.desc()).limit(400))
    best = {}
    for pid, raw, _ in rows:
        score = party_score(party, parse_party(raw))
        if score >= NAME_STRONG and score > best.get(pid, 0):
            best[pid] = score
    return _current(db, sorted(best, key=lambda k: -best[k]))


def search(db: Session, q: str) -> tuple[str, list[Property]]:
    kind = classify(q)
    Q = q.strip().upper()
    if kind == "registration_no":
        ids = db.scalars(select(RecordLink.property_id).where(
            RecordLink.source == "DORIS", RecordLink.source_ref == Q, RecordLink.property_id.is_not(None)))
        return kind, _current(db, ids)
    if kind == "cin":
        key = db.scalar(select(CompanyCin.company_key).where(CompanyCin.cin == Q))
        return kind, _by_company(db, key or "")
    if kind == "khasra":
        khasra = N.norm_khasra(Q)
        keys = [f"R|{w}|{khasra}" for w in re.findall(r"[A-Z]+", Q)]
        return kind, list(db.scalars(select(Property).where(Property.match_key.in_(keys), Property.is_current)))
    if kind == "address":
        house, loc, pin = N.parse_urban(q)
        best, best_score = None, 0.0
        for p in db.scalars(select(Property).where(Property.match_key.like(f"U|{house}|%"), Property.is_current)):
            tokens = frozenset(p.match_key.split("|", 2)[2].split())
            score = N.jaccard(loc, tokens)
            if score > best_score:
                best, best_score = p, score
        return kind, [best] if best is not None and best_score >= ADDR_OK else []
    hits = _by_person(db, parse_party(q))
    return kind, hits or _by_company(db, N.company_key(q))
