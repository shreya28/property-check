"""
Database tables.

Source of truth (never rewritten by the pipeline):
  users, user_sessions, source_records, review_decisions, audit_log, ingest_batches
Derived (rebuilt on every recompute from the tables above):
  properties.summary/report, property_parties, record_links, flags, company_cins
"""
import uuid
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey,
                        Integer, String, Text, UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROLES = ("citizen", "bank", "official", "admin")
SOURCES = ("DORIS", "DLRC", "CERSAI", "MCA21")
LINK_STATUSES = ("auto", "review", "unmatched", "confirmed", "rejected")
DECISIONS = ("confirm", "reject", "reopen")


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSONB}


def _in(col, values):
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True)          # stored lower-case
    display_name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint(_in("role", ROLES), name="ck_users_role"),)


class UserSession(Base):
    __tablename__ = "user_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of the cookie value
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IngestBatch(Base):
    """Legacy (migration 0001). Superseded by sync_runs; kept so old rows stay readable."""
    __tablename__ = "ingest_batches"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_dir: Mapped[str] = mapped_column(Text)
    counts: Mapped[dict] = mapped_column(default=dict)


class SourceRecord(Base):
    """
    Source evidence. Every distinct version of a record is kept; a database trigger
    rejects any change to a stored payload and any deletion. Only `is_latest` moves.
    """
    __tablename__ = "source_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict]                               # exactly as received
    normalized: Mapped[dict]                            # canonical fields read by the engine
    content_hash: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_latest: Mapped[bool] = mapped_column(Boolean, default=True)
    sync_run_id: Mapped[int | None] = mapped_column(ForeignKey("sync_runs.id"))
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("ingest_batches.id"))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (UniqueConstraint("source", "source_ref", "content_hash", name="uq_source_records_version"),)


SYNC_STATUSES = ("queued", "running", "succeeded", "failed", "schema_blocked", "skipped")
SOURCE_STATUSES = ("never_synced", "ok", "running", "failed", "auth_failed", "schema_changed", "disabled",
                   "not_configured", "quota_exceeded")


class SyncRun(Base):
    """One attempt to sync one source. Queued runs are picked up by the background worker."""
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), index=True)
    connector_kind: Mapped[str] = mapped_column(String(12), default="")
    trigger: Mapped[str] = mapped_column(String(12))          # cli | admin | schedule | retry | import
    status: Mapped[str] = mapped_column(String(16))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    force: Mapped[bool] = mapped_column(Boolean, default=False)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_before: Mapped[str | None] = mapped_column(Text)
    cursor_after: Mapped[str | None] = mapped_column(Text)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    inserted: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    unchanged: Mapped[int] = mapped_column(Integer, default=0)
    rejected: Mapped[int] = mapped_column(Integer, default=0)
    error_summary: Mapped[str | None] = mapped_column(Text)   # redacted: no tokens, no record values
    details: Mapped[dict] = mapped_column(default=dict)
    __table_args__ = (CheckConstraint(_in("status", SYNC_STATUSES), name="ck_sync_runs_status"),)


class SyncRejection(Base):
    """A record refused by validation. Reasons name fields and rules, never values."""
    __tablename__ = "sync_rejections"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sync_run_id: Mapped[int] = mapped_column(ForeignKey("sync_runs.id", ondelete="CASCADE"), index=True)
    row_number: Mapped[int | None] = mapped_column(Integer)
    source_ref: Mapped[str] = mapped_column(String(64), default="")
    reasons: Mapped[dict] = mapped_column(default=dict)       # {"reasons": [...]}


class SourceStatus(Base):
    """Current health and freshness of each source, one row per source."""
    __tablename__ = "source_status"
    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    connector_kind: Mapped[str] = mapped_column(String(12), default="")
    status: Mapped[str] = mapped_column(String(16), default="never_synced")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursors: Mapped[dict] = mapped_column(default=dict)       # per connector kind: {"csv": ..., "api": ...}
    schema_fingerprint: Mapped[str | None] = mapped_column(String(64))  # field set of the last good sync (info)
    accepted_fields: Mapped[list] = mapped_column(JSONB, default=list)  # extra fields an admin has approved
    pending_schema: Mapped[dict] = mapped_column(default=dict)  # a blocked schema change awaiting review
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_run_id: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (CheckConstraint(_in("status", SOURCE_STATUSES), name="ck_source_status_status"),)


class Property(Base):
    __tablename__ = "properties"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str | None] = mapped_column(String(16), unique=True)  # P-000123, never reused
    match_key: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(String(8))
    display: Mapped[str] = mapped_column(Text)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    summary: Mapped[dict] = mapped_column(default=dict)
    report: Mapped[dict] = mapped_column(default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PropertyParty(Base):
    """People and companies connected to a property, for name search."""
    __tablename__ = "property_parties"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    property_id: Mapped[int] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(12))   # owner | ror_owner | borrower
    kind: Mapped[str] = mapped_column(String(12))   # person | company | authority
    raw: Mapped[str] = mapped_column(Text)
    name_phonetic: Mapped[str] = mapped_column(Text)  # trigram-indexed
    party_key: Mapped[str] = mapped_column(Text, default="")


class RecordLink(Base):
    __tablename__ = "record_links"
    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    source_ref: Mapped[str] = mapped_column(String(64), primary_key=True)
    property_id: Mapped[int | None] = mapped_column(ForeignKey("properties.id", ondelete="SET NULL"), index=True)
    status: Mapped[str] = mapped_column(String(10))
    confidence: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(default=dict)  # evidence, candidates, original/rejected suggestion
    algorithm_version: Mapped[str] = mapped_column(String(16), default="")
    config_id: Mapped[int | None] = mapped_column(ForeignKey("matching_configs.id"))
    source_version: Mapped[int | None] = mapped_column(Integer)   # version of the source record decided on
    __table_args__ = (CheckConstraint(_in("status", LINK_STATUSES), name="ck_record_links_status"),)


class MatchingConfigRow(Base):
    """An activated set of matching thresholds. Immutable except for deactivation (DB trigger)."""
    __tablename__ = "matching_configs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    algorithm_version: Mapped[str] = mapped_column(String(16))
    thresholds: Mapped[dict]
    config_hash: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")
    activated_by: Mapped[str] = mapped_column(String(120), default="")
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)


DECISION_CAUSES = ("baseline", "new_record", "source_changed", "related_record_changed", "config_activated",
                   "review_decision", "record_removed")


class MatchDecisionHistory(Base):
    """Append-only (DB trigger): every change to a record's matching outcome, with its evidence."""
    __tablename__ = "match_decision_history"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str] = mapped_column(String(64))
    cause: Mapped[str] = mapped_column(String(32))
    old_status: Mapped[str | None] = mapped_column(String(10))
    new_status: Mapped[str | None] = mapped_column(String(10))
    old_property: Mapped[str | None] = mapped_column(String(16))
    new_property: Mapped[str | None] = mapped_column(String(16))
    algorithm_version: Mapped[str] = mapped_column(String(16))
    config_id: Mapped[int] = mapped_column(ForeignKey("matching_configs.id"))
    source_version: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[dict] = mapped_column(default=dict)
    __table_args__ = (CheckConstraint(_in("cause", DECISION_CAUSES), name="ck_match_decision_history_cause"),)


class Flag(Base):
    __tablename__ = "flags"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    property_id: Mapped[int] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    flag_type: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(8))
    detail: Mapped[str] = mapped_column(Text)


class CompanyCin(Base):
    __tablename__ = "company_cins"
    cin: Mapped[str] = mapped_column(String(21), primary_key=True)
    company_key: Mapped[str] = mapped_column(Text)


class ReviewDecision(Base):
    __tablename__ = "review_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(8))
    property_public_id: Mapped[str | None] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (CheckConstraint(_in("decision", DECISIONS), name="ck_review_decisions_decision"),)


class AuditEntry(Base):
    """Append-only: a database trigger rejects UPDATE and DELETE."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(String(16), default="")
    purpose: Mapped[str] = mapped_column(String(32), default="")
    action: Mapped[str] = mapped_column(String(32))
    query: Mapped[str] = mapped_column(Text, default="")
    outcome: Mapped[str] = mapped_column(Text, default="")
    client_ip: Mapped[str] = mapped_column(String(45), default="")


class ApiUsage(Base):
    """Monthly API usage per provider (IST months). Costs in paise."""
    __tablename__ = "api_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    period: Mapped[str] = mapped_column(String(7))             # YYYY-MM
    calls: Mapped[int] = mapped_column(Integer, default=0)
    failed_calls: Mapped[int] = mapped_column(Integer, default=0)
    blocked_calls: Mapped[int] = mapped_column(Integer, default=0)   # refused by quota, budget or approval
    records: Mapped[int] = mapped_column(Integer, default=0)
    cost_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    last_call_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("provider", "period", name="uq_api_usage_period"),)
