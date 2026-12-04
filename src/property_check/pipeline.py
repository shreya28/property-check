"""
Ingestion and recompute.

ingest(): import CSV files for every source through the connector framework (see
property_check.sync), then recompute() once.
recompute(): rebuild every derived table from the latest version of each source record
+ review_decisions, inside one transaction under an advisory lock, so readers never see
a half-built state and two recomputes never interleave.

Matching thresholds come from the configuration activated in the database
(matching_configs), never straight from config/matching.toml, so editing the file can't
silently change stored decisions. Every change to a record's outcome is written to the
append-only match_decision_history with its cause and evidence.

Recompute is still a full rebuild on each change. That takes well under a second on the
demo data; incremental recompute per property is needed before real volumes.
"""
import getpass
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import audit, reports
from .connectors import registry
from .matching import config as MC
from .matching import engine as E
from .matching import normalise as N
from .models import (CompanyCin, Flag, MatchDecisionHistory, MatchingConfigRow, Property, PropertyParty,
                     RecordLink, ReviewDecision, SourceRecord)
from .processing import prepare_row

RECOMPUTE_LOCK = 4242_0001


class DecisionError(ValueError):
    """The decision being applied is invalid; nothing was changed."""


class MatchingVersionError(RuntimeError):
    """The active matching configuration was made for a different algorithm version."""


def active_config(session: Session, bootstrap: bool = True) -> MatchingConfigRow | None:
    """The matching configuration in force. On a fresh database it is created once from the file."""
    row = session.scalar(select(MatchingConfigRow).where(MatchingConfigRow.is_active))
    if row is None and bootstrap:
        cfg = MC.load_file()
        row = MatchingConfigRow(algorithm_version=cfg.algorithm_version, thresholds=cfg.thresholds.as_dict(),
                                config_hash=cfg.config_hash, note="Initial configuration from config/matching.toml",
                                activated_by="system", is_active=True)
        session.add(row)
        session.flush()
    return row


def _usable(row: MatchingConfigRow) -> E.Thresholds:
    if row.algorithm_version != E.ALGORITHM_VERSION:
        raise MatchingVersionError(
            f"Stored decisions were made by matching algorithm {row.algorithm_version}; this code is "
            f"{E.ALGORITHM_VERSION}. Nothing was re-matched. Evaluate, review `property-check matching diff`, "
            "then `property-check matching activate --note ...` to switch.")
    return MC.from_stored(row.algorithm_version, row.thresholds).thresholds


def _source_versions(session: Session) -> dict:
    feeds = {spec.source: spec.feeds for spec in registry.specs() if spec.feeds}
    return {(feeds[src], ref): v for src, ref, v in session.execute(
        select(SourceRecord.source, SourceRecord.source_ref, SourceRecord.version).where(SourceRecord.is_latest))
        if src in feeds}


def _public_ids(session: Session, eng) -> tuple[dict, dict]:
    """Engine pid -> public ID for properties that already exist; new ones get 'new:<key>'."""
    existing = {k: pub for k, pub in session.execute(select(Property.match_key, Property.public_id))}
    pub = {p.pid: existing.get(E.match_key(p)) or f"new:{E.match_key(p)}" for p in eng.props}
    return pub, {v: k for k, v in pub.items()}


def _replay(session: Session, eng, engine_pid: dict, strict_decision_id: int | None = None) -> int:
    """Re-apply every review decision in order. Returns how many no longer apply."""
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
    return skipped


_EP = re.compile(r"\bEP-\d{4,}\b")


def _publicise(value, pub: dict):
    """Replace internal engine IDs (EP-0001) with public property IDs in text and nested evidence."""
    if isinstance(value, str):
        return _EP.sub(lambda m: pub.get(m.group(0), m.group(0)), value)
    if isinstance(value, list):
        return [_publicise(v, pub) for v in value]
    if isinstance(value, dict):
        return {k: _publicise(v, pub) for k, v in value.items()}
    return value


def _stored_outcomes(session: Session) -> dict:
    return {(src, ref): (status, pub, ver, alg) for src, ref, status, pub, ver, alg in session.execute(
        select(RecordLink.source, RecordLink.source_ref, RecordLink.status, Property.public_id,
               RecordLink.source_version, RecordLink.algorithm_version)
        .outerjoin(Property, Property.id == RecordLink.property_id))}


def matching_diff(session: Session, proposed: MC.MatchingConfig) -> dict:
    """
    What would change if `proposed` were activated: the proposed engine (with every review
    decision replayed) against the decisions stored now. Read-only.
    """
    if proposed.algorithm_version != E.ALGORITHM_VERSION:
        raise MatchingVersionError(f"The proposed config is for algorithm {proposed.algorithm_version}; "
                                   f"this code is {E.ALGORITHM_VERSION}.")
    eng = E.build_from_rows(latest_rows(session), proposed.thresholds)
    pub, engine_pid = _public_ids(session, eng)
    _replay(session, eng, engine_pid)
    stored = _stored_outcomes(session)
    changes = []
    for m in eng.matches:
        new = (m["status"], pub.get(m["pid"]) if m["pid"] else None)
        old = stored.get((m["source"], m["ref"]))
        if old is None or old[:2] != new:
            changes.append({"source": m["source"], "ref": m["ref"],
                            "from_status": old[0] if old else None, "from_property": old[1] if old else None,
                            "to_status": new[0], "to_property": new[1],
                            "reason": _publicise(m["reason"], pub)})
    gone = set(stored) - {(m["source"], m["ref"]) for m in eng.matches}
    changes += [{"source": s, "ref": r, "from_status": stored[(s, r)][0], "from_property": stored[(s, r)][1],
                 "to_status": None, "to_property": None, "reason": "record no longer present"} for s, r in sorted(gone)]
    active = active_config(session, bootstrap=False)
    return {"active": {"id": active.id, "algorithm_version": active.algorithm_version,
                       "config_hash": active.config_hash, "thresholds": active.thresholds} if active else None,
            "proposed": proposed.as_dict(), "changes": changes,
            "summary": dict(Counter(f"{c['from_status']} -> {c['to_status']}" for c in changes))}


def matching_overview(session: Session, history_limit: int = 15) -> dict:
    """Admin view: configuration in force, whether the file proposes a different one, recent changes."""
    row = active_config(session, bootstrap=False)
    try:
        file_cfg, file_error = MC.load_file(), None
    except MC.MatchingConfigError as e:
        file_cfg, file_error = None, str(e)
    causes = dict(session.execute(select(MatchDecisionHistory.cause, func.count())
                                  .group_by(MatchDecisionHistory.cause)).all())
    recent = session.scalars(select(MatchDecisionHistory).order_by(MatchDecisionHistory.id.desc())
                             .limit(history_limit)).all()
    by_version = dict(session.execute(select(RecordLink.algorithm_version, func.count())
                                      .group_by(RecordLink.algorithm_version)).all())
    return {
        "engine_version": E.ALGORITHM_VERSION,
        "active": None if row is None else {
            "id": row.id, "algorithm_version": row.algorithm_version, "config_hash": row.config_hash,
            "thresholds": row.thresholds, "note": row.note, "activated_by": row.activated_by,
            "activated_at": row.activated_at.isoformat()},
        "version_mismatch": bool(row and row.algorithm_version != E.ALGORITHM_VERSION),
        "file": file_cfg.as_dict() if file_cfg else None, "file_error": file_error,
        "file_differs": bool(row and file_cfg and file_cfg.config_hash != row.config_hash),
        "decisions_by_version": by_version,
        "history_by_cause": causes,
        "recent_changes": [{"at": h.at.isoformat(), "source": h.source, "ref": h.source_ref, "cause": h.cause,
                            "from": [h.old_status, h.old_property], "to": [h.new_status, h.new_property],
                            "algorithm_version": h.algorithm_version, "config_id": h.config_id} for h in recent],
    }


def activate_config(session: Session, proposed: MC.MatchingConfig, note: str, actor: str | None = None,
                    user=None) -> dict:
    """
    Make `proposed` the configuration in force and re-match everything with it. Every changed
    decision is written to match_decision_history with cause 'config_activated'. The caller commits.
    """
    note = (note or "").strip()
    if not note:
        raise ValueError("Say why the configuration is changing (--note).")
    if proposed.algorithm_version != E.ALGORITHM_VERSION:
        raise MatchingVersionError(f"The proposed config is for algorithm {proposed.algorithm_version}; "
                                   f"this code is {E.ALGORITHM_VERSION}.")
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": RECOMPUTE_LOCK})
    current = active_config(session, bootstrap=False)
    if current and current.config_hash == proposed.config_hash:
        return {"changed": False, "config_id": current.id, "message": "That configuration is already active."}
    if current:
        current.is_active = False
        session.flush()
    row = MatchingConfigRow(algorithm_version=proposed.algorithm_version,
                            thresholds=proposed.thresholds.as_dict(), config_hash=proposed.config_hash,
                            note=note[:1000], activated_by=(actor or f"cli:{getpass.getuser()}")[:120],
                            is_active=True)
    session.add(row)
    session.flush()
    stats = recompute(session, cause="config_activated")
    audit.record(session, action="matching_activate", user=user, purpose="administration",
                 query=f"config {row.id} ({row.config_hash}, algorithm {row.algorithm_version})",
                 outcome=f"{stats['decisions_changed']} decisions changed | note: {note}")
    return {"changed": True, "config_id": row.id, "previous_config_id": current.id if current else None,
            "recompute": stats}


def ingest(session: Session, data_dir: str | Path, force: bool = False) -> dict:
    """
    Manual CSV import for every source that has a CSV file, regardless of each source's
    configured connector. Each source is its own transactional sync; derived tables are
    recomputed once at the end if anything changed.
    """
    from .sync import run_sync
    outcomes = {}
    for spec in registry.specs():
        if spec.csv_file and (Path(data_dir) / "sources" / spec.csv_file).is_file():
            outcomes[spec.source] = run_sync(spec.source, trigger="import", data_dir=data_dir, force_kind="csv",
                                             force=force, recompute=False)
    changed = any(o["inserted"] or o["updated"] for o in outcomes.values())
    stats = None
    if changed or force:
        try:
            stats = recompute(session)
        except MatchingVersionError as e:
            session.rollback()
            stats = {"paused": str(e)}
    session.commit()
    return {"sources": outcomes, "recompute": stats}


def latest_rows(session: Session, prepared: bool = True) -> dict[str, list[dict]]:
    """Latest version of every record, grouped by the engine record type its source feeds."""
    feeds = {spec.source: spec.feeds for spec in registry.specs() if spec.feeds}
    rows = defaultdict(list)
    for source, normalized in session.execute(select(SourceRecord.source, SourceRecord.normalized)
                                              .where(SourceRecord.is_latest)):
        if source in feeds:
            rows[feeds[source]].append(prepare_row(feeds[source], normalized) if prepared else normalized)
    return rows


def _phonetic(party) -> str:
    if party.kind == "person":
        return " ".join(N.phonetic(t) for t in party.tokens)
    return party.key


def recompute(session: Session, strict_decision_id: int | None = None, cause: str | None = None,
              cause_keys: set | None = None) -> dict:
    """
    Rebuild derived tables with the active matching configuration. If strict_decision_id is
    given and that decision can't be applied, raise DecisionError (the caller rolls back).
    Older decisions that no longer apply, for example because the data changed, are skipped
    and counted. Raises MatchingVersionError, changing nothing, if the active configuration
    belongs to another algorithm version.

    Changed outcomes are logged with `cause` (for the records in cause_keys, or all if None);
    otherwise as new_record, source_changed or related_record_changed.
    """
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": RECOMPUTE_LOCK})
    cfg = active_config(session)
    thresholds = _usable(cfg)
    stored = _stored_outcomes(session)
    versions = _source_versions(session)

    eng = E.build_from_rows(latest_rows(session), thresholds)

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

    skipped = _replay(session, eng, engine_pid, strict_decision_id)

    to_pub = lambda pid: pub.get(pid) if pid else None
    by_pid = defaultdict(list)
    for m in eng.matches:
        if m["pid"]:
            by_pid[m["pid"]].append(_publicise(m, pub))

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

    links, history = [], []
    for m in eng.matches:
        key = (m["source"], m["ref"])
        ch = eng.charge_index.get(key)
        original = m.get("original")
        evidence = _publicise(m["evidence"], pub)
        new_pub = to_pub(m["pid"])
        links.append({
            "source": m["source"], "source_ref": m["ref"],
            "property_id": db_of[m["pid"]].id if m["pid"] else None,
            "status": m["status"], "confidence": m["confidence"], "reason": _publicise(m["reason"], pub),
            "algorithm_version": E.ALGORITHM_VERSION, "config_id": cfg.id, "source_version": versions.get(key),
            "details": {
                "evidence": evidence,
                "candidates": [to_pub(c) for c in (ch or {}).get("candidates", [])],
                "original": _publicise({**original, "pid": to_pub(original["pid"])}, pub) if original else None,
                "rejected_pid": to_pub(m.get("rejected_pid")),
                "resolvable": ch is not None,
            }})
        old = stored.get(key)
        legacy = old is not None and not old[3]  # decided before decisions were versioned
        if old is not None and old[:2] == (m["status"], new_pub) and not legacy:
            continue
        if old is None:
            why = "new_record"
        elif legacy:
            why = "baseline"
        elif cause and (cause_keys is None or key in cause_keys):
            why = cause
        elif old[2] != versions.get(key):
            why = "source_changed"
        else:
            why = "related_record_changed"
        history.append({"source": m["source"], "source_ref": m["ref"], "cause": why,
                        "old_status": old[0] if old else None, "new_status": m["status"],
                        "old_property": old[1] if old else None, "new_property": new_pub,
                        "algorithm_version": E.ALGORITHM_VERSION, "config_id": cfg.id,
                        "source_version": versions.get(key), "evidence": evidence})
    for key in sorted(set(stored) - {(m["source"], m["ref"]) for m in eng.matches}):
        old = stored[key]
        history.append({"source": key[0], "source_ref": key[1], "cause": "record_removed",
                        "old_status": old[0], "new_status": None, "old_property": old[1], "new_property": None,
                        "algorithm_version": E.ALGORITHM_VERSION, "config_id": cfg.id, "source_version": None,
                        "evidence": {}})

    for table, values in ((PropertyParty, parties), (Flag, flags), (RecordLink, links),
                          (MatchDecisionHistory, history)):
        for i in range(0, len(values), 1000):
            session.execute(insert(table).values(values[i:i + 1000]))
    if eng.cin_to_key:
        session.execute(insert(CompanyCin).values([{"cin": c, "company_key": k} for c, k in eng.cin_to_key.items()]))

    status = defaultdict(int)
    for m in eng.matches:
        status[m["status"]] += 1
    return {"properties": len(eng.props), "loans": sum(len(p.charges) for p in eng.props),
            "warnings": len(flags), "links": dict(status), "decisions_skipped": skipped,
            "decisions_changed": sum(1 for h in history if h["cause"] != "baseline"),
            "history_entries": len(history), "algorithm_version": E.ALGORITHM_VERSION, "config_id": cfg.id}
