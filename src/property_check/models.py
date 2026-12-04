"""
Database tables.

Operations (migration 0007, see docs/DEPLOYMENT.md):
  worker_heartbeats, ops_alerts; uploaded_documents.storage_key (object storage)
Security (migration 0006, see docs/SECURITY.md):
  user_mfa, mfa_recovery_codes, login_challenges, rate_counters, user_identities; session metadata
Source of truth (never rewritten by the pipeline):
  users, user_sessions, source_records, review_decisions, audit_log, ingest_batches
Privacy governance (migration 0005, see docs/PRIVACY.md):
  organisations, governance_policies, notice_acknowledgements, privacy_requests (+ events),
  uploaded_documents, privacy_incidents (+ events), retention_runs, legal_holds, access_reviews
Derived (rebuilt on every recompute from the tables above):
  properties.summary/report, property_parties, record_links, flags, company_cins
"""
import uuid
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey,
                        Integer, LargeBinary, String, Text, UniqueConstraint, func)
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


ORG_KINDS = ("bank", "government", "law_firm", "platform", "other")


class Organisation(Base):
    """The bank, department or firm a user works for. Bank and official users must belong to one."""
    __tablename__ = "organisations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (CheckConstraint(_in("kind", ORG_KINDS), name="ck_organisations_kind"),)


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
    organisation_id: Mapped[int | None] = mapped_column(ForeignKey("organisations.id"), index=True)
    erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint(_in("role", ROLES), name="ck_users_role"),)


class UserSession(Base):
    """
    One row per session token. The cookie holds a random 256-bit token; only its SHA-256 is stored.
    Rotation replaces the row (same family_id); the old row stays valid for a short grace period
    so requests already in flight don't fail.
    """
    __tablename__ = "user_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of the cookie value
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))       # absolute expiry
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), default=uuid.uuid4, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # sign-in time of the family
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str] = mapped_column(String(45), default="")
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    auth_method: Mapped[str] = mapped_column(String(40), default="password")    # password | sso:<provider>
    mfa_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    restricted: Mapped[str | None] = mapped_column(String(24))                 # mfa_enrolment: set up 2FA first
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspicious: Mapped[list] = mapped_column(JSONB, default=list)               # reasons, e.g. ["ip_changed"]


class UserMFA(Base):
    """A user's TOTP secret, encrypted with PC_MFA_ENCRYPTION_KEYS (never stored in plain text)."""
    __tablename__ = "user_mfa"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    secret_enc: Mapped[str | None] = mapped_column(Text)
    pending_secret_enc: Mapped[str | None] = mapped_column(Text)
    pending_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_step: Mapped[int] = mapped_column(BigInteger, default=0)     # newest TOTP time step used (no replay)


class RecoveryCode(Base):
    """Single-use recovery codes. Only a SHA-256 of each 80-bit code is stored."""
    __tablename__ = "mfa_recovery_codes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginChallenge(Base):
    """A half-finished sign-in: password accepted, two-factor code awaited; or an SSO round trip."""
    __tablename__ = "login_challenges"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))                  # mfa | sso
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[dict] = mapped_column(default=dict)


class RateCounter(Base):
    """Fixed-window request counters (an UNLOGGED table: fast, and losing it on a crash is harmless)."""
    __tablename__ = "rate_counters"
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)


class UserIdentity(Base):
    """Links an SSO identity (provider + subject) to a pre-provisioned user."""
    __tablename__ = "user_identities"
    provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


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
    """
    Append-only: a database trigger rejects DELETE, TRUNCATE and every UPDATE except one: retention
    or erasure may blank query, outcome and client_ip (and drop keys from details) once, inside a
    transaction that has declared a retention run. Who, when, role, purpose and action stay forever.
    """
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
    organisation_id: Mapped[int | None] = mapped_column(ForeignKey("organisations.id"))
    details: Mapped[dict] = mapped_column(default=dict)   # input_type, reference, policy_version, denial code
    redacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GovernancePolicy(Base):
    """One version of the privacy policy. Immutable except for deactivation (DB trigger)."""
    __tablename__ = "governance_policies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, unique=True)
    policy: Mapped[dict]
    policy_hash: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")
    activated_by: Mapped[str] = mapped_column(String(254), default="")
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)


class NoticeAcknowledgement(Base):
    """Append-only: a user acknowledged a version of the privacy notice."""
    __tablename__ = "notice_acknowledgements"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    notice_version: Mapped[str] = mapped_column(String(40))
    policy_version: Mapped[int] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


REQUEST_KINDS = ("access", "correction", "erasure", "grievance")
REQUEST_STATUSES = ("submitted", "in_progress", "awaiting_requester", "resolved", "rejected", "withdrawn")


class PrivacyRequest(Base):
    __tablename__ = "privacy_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ref: Mapped[str | None] = mapped_column(String(12), unique=True)     # PR-000001, set after insert
    kind: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(20), default="submitted")
    requester_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    organisation_id: Mapped[int | None] = mapped_column(ForeignKey("organisations.id"))
    subject: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(16))               # correction of a registry record
    source_ref: Mapped[str | None] = mapped_column(String(64))
    property_public_id: Mapped[str | None] = mapped_column(String(16))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    resolution: Mapped[str] = mapped_column(Text, default="")
    outcome_code: Mapped[str] = mapped_column(String(32), default="")    # e.g. referred_to_source, account_erased
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint(_in("kind", REQUEST_KINDS), name="ck_privacy_requests_kind"),
                      CheckConstraint(_in("status", REQUEST_STATUSES), name="ck_privacy_requests_status"))


class PrivacyRequestEvent(Base):
    """Append-only history of a privacy request."""
    __tablename__ = "privacy_request_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("privacy_requests.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    actor_role: Mapped[str] = mapped_column(String(16), default="")
    kind: Mapped[str] = mapped_column(String(24))
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str | None] = mapped_column(String(20))
    note: Mapped[str] = mapped_column(Text, default="")
    visible_to_requester: Mapped[bool] = mapped_column(Boolean, default=True)


class UploadedDocument(Base):
    """A supporting document attached to a privacy request. Deletable by retention only."""
    __tablename__ = "uploaded_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("privacy_requests.id"), index=True)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    filename: Mapped[str] = mapped_column(String(120))
    content_type: Mapped[str] = mapped_column(String(40))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    # Exactly one of these: the bytes in the database, or a key in object storage (docstore.py).
    content: Mapped[bytes | None] = mapped_column(LargeBinary)
    storage_key: Mapped[str | None] = mapped_column(String(200))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (CheckConstraint("(content IS NULL) <> (storage_key IS NULL)", name="ck_uploaded_documents_store"),)


INCIDENT_SEVERITIES = ("low", "medium", "high", "critical")
INCIDENT_STATUSES = ("open", "investigating", "contained", "resolved", "closed")


class PrivacyIncident(Base):
    __tablename__ = "privacy_incidents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ref: Mapped[str | None] = mapped_column(String(12), unique=True)     # PI-000001, set after insert
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(16), default="open")
    categories: Mapped[list] = mapped_column(JSONB, default=list)
    affected_estimate: Mapped[int | None] = mapped_column(Integer)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reported_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    board_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    principals_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint(_in("severity", INCIDENT_SEVERITIES), name="ck_privacy_incidents_severity"),
                      CheckConstraint(_in("status", INCIDENT_STATUSES), name="ck_privacy_incidents_status"))


class PrivacyIncidentEvent(Base):
    """Append-only history of an incident."""
    __tablename__ = "privacy_incident_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("privacy_incidents.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(24))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str | None] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")


class RetentionRun(Base):
    """A retention preview or execution, with per-category results. Kept permanently."""
    __tablename__ = "retention_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(10))                        # preview | execute
    status: Mapped[str] = mapped_column(String(12), default="running")  # running | succeeded | failed
    triggered_by: Mapped[str] = mapped_column(String(254))
    note: Mapped[str] = mapped_column(Text, default="")
    policy_version: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    results: Mapped[dict] = mapped_column(default=dict)


class LegalHold(Base):
    """Stops retention and erasure from touching a user's records (or a whole category)."""
    __tablename__ = "legal_holds"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    category: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(Text)
    placed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    release_note: Mapped[str] = mapped_column(Text, default="")
    __table_args__ = (CheckConstraint("(user_id IS NULL) <> (category IS NULL)", name="ck_legal_holds_scope"),)


class AccessReview(Base):
    """An administrator's sign-off that they reviewed data access for a period."""
    __tablename__ = "access_reviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str] = mapped_column(Text)
    findings: Mapped[dict] = mapped_column(default=dict)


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


class WorkerHeartbeat(Base):
    """A background worker checking in. Stale heartbeats raise an alert."""
    __tablename__ = "worker_heartbeats"
    name: Mapped[str] = mapped_column(String(120), primary_key=True)     # host:pid:role
    role: Mapped[str] = mapped_column(String(32))                        # sync-worker | backup
    release: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_beat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    jobs_done: Mapped[int] = mapped_column(Integer, default=0)
    jobs_failed: Mapped[int] = mapped_column(Integer, default=0)
    last_job_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OpsAlert(Base):
    """Operational alerts, de-duplicated by key. Messages hold counts and source names only."""
    __tablename__ = "ops_alerts"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    severity: Mapped[str] = mapped_column(String(12))
    message: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint("severity IN ('warning', 'critical')", name="ck_ops_alerts_severity"),)
