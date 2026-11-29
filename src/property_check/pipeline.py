"""
Ingestion and recompute.

ingest(): upsert raw source records, then recompute().
recompute(): rebuild every derived table from source_records + review_decisions,
inside one transaction under an advisory lock, so readers never see a half-built
state and two recomputes never interleave.

Milestone 1 recomputes everything on each change. That takes well under a second
on the demo data; incremental recompute per property is needed before real volumes.
"""
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import reports
from .connectors import csv_connectors
from .matching import engine as E
from .matching import normalise as N
from .models import (CompanyCin, Flag, IngestBatch, Property, PropertyParty, RecordLink, ReviewDecision,
                     SourceRecord)

RECOMPUTE_LOCK = 4242_0001


class DecisionError(ValueError):
    """The decision being applied is invalid; nothing was changed."""


def ingest(session: Session, data_dir: str | Path) -> dict:
    batch = IngestBatch(source_dir=str(data_dir))
    session.add(batch)
    session.flush()
    counts = {}
    for conn in csv_connectors(data_dir):
        rows = [{"source": conn.source, "source_ref": ref, "payload": row, "batch_id": batch.id}
                for ref, row in conn.records()]
        for i in range(0, len(rows), 500):
            stmt = insert(SourceRecord).values(rows[i:i + 500])
            session.execute(stmt.on_conflict_do_update(
                constraint="uq_source_records_ref",
                set_={"payload": stmt.excluded.payload, "batch_id": stmt.excluded.batch_id}))
        counts[conn.source] = len(rows)
    stats = recompute(session)
    batch.counts = {"records": counts, **stats}
    batch.finished_at = datetime.now(timezone.utc)
    session.commit()
    return batch.counts


def _phonetic(party) -> str:
    if party.kind == "person":
        return " ".join(N.phonetic(t) for t in party.tokens)
    return party.key


def recompute(session: Session, strict_decision_id: int | None = None) -> dict:
    """
    Rebuild derived tables. If strict_decision_id is given and that decision can't be
    applied, raise DecisionError (the caller rolls back). Older decisions that no longer
    apply, for example because the data changed, are skipped and counted.
    """
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": RECOMPUTE_LOCK})

    rows = defaultdict(list)
    for source, payload in session.execute(select(SourceRecord.source, SourceRecord.payload)):
        rows[source].append(payload)
    eng = E.build_from_rows(rows)

    # Stable public IDs: the same match key keeps the same P-number across rebuilds.
    existing = {p.match_key: p for p in session.scalars(select(Property))}
    db_of = {}
    for p in eng.props:
        key = E.match_key(p)
        row = existing.get(key)
        if row is None:
            row = Property(match_key=key, kind=p.kind, display=p.display)
            session.add(row)
            session.flush()
            row.public_id = f"P-{row.id:06d}"
        db_of[p.pid] = row
    pub = {pid: row.public_id for pid, row in db_of.items()}
    engine_pid = {v: k for k, v in pub.items()}

    skipped = 0
    for d in session.scalars(select(ReviewDecision).order_by(ReviewDecision.id)):
        try:
            target = None
            if d.property_public_id:
                target = engine_pid.get(d.property_public_id)
                if target is None:
                    raise ValueError(f"No property with ID {d.property_public_id}.")
            eng.apply_decision(d.source, d.source_ref, d.decision, target)
        except ValueError as e:
            if d.id == strict_decision_id:
                raise DecisionError(str(e)) from e
            skipped += 1

    to_pub = lambda pid: pub.get(pid) if pid else None
    by_pid = defaultdict(list)
    for m in eng.matches:
        if m["pid"]:
            by_pid[m["pid"]].append(m)

    for table in (PropertyParty, Flag, RecordLink, CompanyCin):
        session.execute(delete(table))
    session.execute(update(Property).values(is_current=False))
    now = datetime.now(timezone.utc)

    parties, flags = [], []
    for p in eng.props:
        row = db_of[p.pid]
        row.kind, row.display, row.is_current, row.updated_at = p.kind, p.display, True, now
        row.summary = reports.summary(eng, p, row.public_id)
        row.report = reports.detail(eng, p, row.public_id, by_pid[p.pid])
        people = ([("owner", o) for o in eng.current_owners(p)]
                  + [("ror_owner", r["owner"]) for r in p.ror]
                  + [("borrower", c["borrower"]) for c in p.links if c["status"] == "auto"])
        seen = set()
        for role, party in people:
            k = (role, party.raw)
            if k not in seen:
                seen.add(k)
                parties.append({"property_id": row.id, "role": role, "kind": party.kind, "raw": party.raw,
                                "name_phonetic": _phonetic(party), "party_key": party.key})
        flags += [{"property_id": row.id, "flag_type": f, "severity": s, "detail": d} for f, s, d in p.flags]

    links = []
    for m in eng.matches:
        ch = eng.charge_index.get((m["source"], m["ref"]))
        original = m.get("original")
        links.append({
            "source": m["source"], "source_ref": m["ref"],
            "property_id": db_of[m["pid"]].id if m["pid"] else None,
            "status": m["status"], "confidence": m["confidence"], "reason": m["reason"],
            "details": {
                "candidates": [to_pub(c) for c in (ch or {}).get("candidates", [])],
                "original": {**original, "pid": to_pub(original["pid"])} if original else None,
                "rejected_pid": to_pub(m.get("rejected_pid")),
                "resolvable": ch is not None,
            }})

    for table, values in ((PropertyParty, parties), (Flag, flags), (RecordLink, links)):
        for i in range(0, len(values), 1000):
            session.execute(insert(table).values(values[i:i + 1000]))
    if eng.cin_to_key:
        session.execute(insert(CompanyCin).values([{"cin": c, "company_key": k} for c, k in eng.cin_to_key.items()]))

    status = defaultdict(int)
    for m in eng.matches:
        status[m["status"]] += 1
    return {"properties": len(eng.props), "loans": sum(len(p.charges) for p in eng.props),
            "warnings": len(flags), "links": dict(status), "decisions_skipped": skipped}
