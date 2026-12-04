"""Privacy governance (DPDP-oriented): organisations, versioned privacy policy, notice
acknowledgements, privacy requests, uploaded documents, incidents, retention runs, legal holds
and access reviews.

The audit log stays append-only. Its trigger now allows exactly one kind of UPDATE: a retention
or erasure run may blank the personal content (query, outcome, client IP, and drop keys from
details) of search, report-access and sign-in entries, once. The entry itself, with who, when,
role, purpose and action, is never removed. Administrative entries can never be redacted.

Existing bank and official users are NOT linked to any organisation by this migration: they
cannot search until an administrator links them (secure default).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

REDACTABLE = ("search", "search_denied", "view_report", "report_denied", "login", "login_failed", "logout")
APPEND_ONLY = ("notice_acknowledgements", "privacy_request_events", "privacy_incident_events", "access_reviews")


def _in(col, values):
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "organisations",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(160), nullable=False, unique=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(_in("kind", ("bank", "government", "law_firm", "platform", "other")),
                           name="ck_organisations_kind"),
    )
    op.add_column("users", sa.Column("organisation_id", sa.Integer, sa.ForeignKey("organisations.id")))
    op.create_index("ix_users_organisation_id", "users", ["organisation_id"])
    op.add_column("users", sa.Column("erased_at", sa.DateTime(timezone=True)))

    # ------------------------------------------------------------ audit log
    op.add_column("audit_log", sa.Column("organisation_id", sa.Integer, sa.ForeignKey("organisations.id")))
    op.add_column("audit_log", sa.Column("details", JSONB, nullable=False, server_default="{}"))
    op.add_column("audit_log", sa.Column("redacted_at", sa.DateTime(timezone=True)))
    op.create_index("ix_audit_log_user_action_at", "audit_log", ["user_id", "action", "at"])
    op.execute(f"""
        CREATE FUNCTION audit_log_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND coalesce(current_setting('pc.redaction', true), '') ~ '^(retention|erasure):[0-9]+$'
               AND OLD.redacted_at IS NULL AND NEW.redacted_at IS NOT NULL
               AND OLD.action IN ({", ".join(repr(a) for a in REDACTABLE)})
               AND NEW.id = OLD.id AND NEW.at = OLD.at AND NEW.action = OLD.action
               AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id AND NEW.role = OLD.role
               AND NEW.purpose = OLD.purpose
               AND NEW.organisation_id IS NOT DISTINCT FROM OLD.organisation_id
               AND NEW.query = '[redacted]' AND NEW.outcome = '[redacted]' AND NEW.client_ip = ''
               AND NEW.details <@ OLD.details THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'audit_log is append-only (only retention redaction of personal content is allowed)';
        END $$;
    """)
    op.execute("DROP TRIGGER audit_log_no_update_delete ON audit_log")
    op.execute("DROP TRIGGER audit_log_no_truncate ON audit_log")
    op.execute("CREATE TRIGGER audit_log_guard_row BEFORE UPDATE OR DELETE ON audit_log "
               "FOR EACH ROW EXECUTE FUNCTION audit_log_guard()")
    op.execute("CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log "
               "FOR EACH STATEMENT EXECUTE FUNCTION audit_log_append_only()")

    # ------------------------------------------------------------ policy versions
    op.create_table(
        "governance_policies",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("version", sa.Integer, nullable=False, unique=True),
        sa.Column("policy", JSONB, nullable=False),
        sa.Column("policy_hash", sa.String(16), nullable=False),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("activated_by", sa.String(254), nullable=False, server_default=""),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index("uq_governance_policies_one_active", "governance_policies", ["is_active"], unique=True,
                    postgresql_where=sa.text("is_active"))
    op.execute("""
        CREATE FUNCTION governance_policies_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
                RAISE EXCEPTION 'governance_policies rows are never deleted';
            END IF;
            IF NEW.version IS DISTINCT FROM OLD.version OR NEW.policy IS DISTINCT FROM OLD.policy
               OR NEW.policy_hash IS DISTINCT FROM OLD.policy_hash OR NEW.note IS DISTINCT FROM OLD.note
               OR NEW.activated_by IS DISTINCT FROM OLD.activated_by
               OR NEW.activated_at IS DISTINCT FROM OLD.activated_at
               OR (NEW.is_active AND NOT OLD.is_active) THEN
                RAISE EXCEPTION 'governance_policies rows are immutable (only deactivation is allowed)';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute("CREATE TRIGGER governance_policies_immutable BEFORE UPDATE OR DELETE ON governance_policies "
               "FOR EACH ROW EXECUTE FUNCTION governance_policies_guard()")
    op.execute("CREATE TRIGGER governance_policies_no_truncate BEFORE TRUNCATE ON governance_policies "
               "FOR EACH STATEMENT EXECUTE FUNCTION governance_policies_guard()")

    op.create_table(
        "notice_acknowledgements",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("notice_version", sa.String(40), nullable=False),
        sa.Column("policy_version", sa.Integer, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    # ------------------------------------------------------------ privacy requests
    op.create_table(
        "privacy_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("ref", sa.String(12), unique=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="submitted"),
        sa.Column("requester_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("organisation_id", sa.Integer, sa.ForeignKey("organisations.id")),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("source", sa.String(16)),
        sa.Column("source_ref", sa.String(64)),
        sa.Column("property_public_id", sa.String(16)),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("assigned_to", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("resolution", sa.Text, nullable=False, server_default=""),
        sa.Column("outcome_code", sa.String(32), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(_in("kind", ("access", "correction", "erasure", "grievance")),
                           name="ck_privacy_requests_kind"),
        sa.CheckConstraint(_in("status", ("submitted", "in_progress", "awaiting_requester", "resolved", "rejected",
                                          "withdrawn")), name="ck_privacy_requests_status"),
    )
    op.create_table(
        "privacy_request_events",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("request_id", sa.Integer, sa.ForeignKey("privacy_requests.id"), nullable=False, index=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("actor_id", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("actor_role", sa.String(16), nullable=False, server_default=""),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("from_status", sa.String(20)),
        sa.Column("to_status", sa.String(20)),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("visible_to_requester", sa.Boolean, nullable=False, server_default=sa.true()),
    )
    op.create_table(
        "uploaded_documents",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("request_id", sa.Integer, sa.ForeignKey("privacy_requests.id"), nullable=False, index=True),
        sa.Column("uploaded_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("filename", sa.String(120), nullable=False),
        sa.Column("content_type", sa.String(40), nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary, nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # Documents are never edited, and only a retention run may delete them.
    op.execute("""
        CREATE FUNCTION uploaded_documents_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               AND coalesce(current_setting('pc.redaction', true), '') ~ '^retention:[0-9]+$' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'uploaded_documents are never edited, and only a retention run may delete them';
        END $$;
    """)
    op.execute("CREATE TRIGGER uploaded_documents_guard_row BEFORE UPDATE OR DELETE ON uploaded_documents "
               "FOR EACH ROW EXECUTE FUNCTION uploaded_documents_guard()")
    op.execute("CREATE TRIGGER uploaded_documents_no_truncate BEFORE TRUNCATE ON uploaded_documents "
               "FOR EACH STATEMENT EXECUTE FUNCTION uploaded_documents_guard()")

    # ------------------------------------------------------------ incidents
    op.create_table(
        "privacy_incidents",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("ref", sa.String(12), unique=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("severity", sa.String(10), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("categories", JSONB, nullable=False, server_default="[]"),
        sa.Column("affected_estimate", sa.Integer),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reported_by", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("board_notified_at", sa.DateTime(timezone=True)),
        sa.Column("principals_notified_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(_in("severity", ("low", "medium", "high", "critical")),
                           name="ck_privacy_incidents_severity"),
        sa.CheckConstraint(_in("status", ("open", "investigating", "contained", "resolved", "closed")),
                           name="ck_privacy_incidents_status"),
    )
    op.create_table(
        "privacy_incident_events",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("privacy_incidents.id"), nullable=False, index=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("actor_id", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("from_status", sa.String(16)),
        sa.Column("to_status", sa.String(16)),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
    )

    # ------------------------------------------------------------ retention, holds, reviews
    op.create_table(
        "retention_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="running"),
        sa.Column("triggered_by", sa.String(254), nullable=False),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("policy_version", sa.Integer, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("results", JSONB, nullable=False, server_default="{}"),
        sa.CheckConstraint("mode IN ('preview', 'execute')", name="ck_retention_runs_mode"),
    )
    op.create_table(
        "legal_holds",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), index=True),
        sa.Column("category", sa.String(32)),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("placed_by", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.Column("released_by", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("release_note", sa.Text, nullable=False, server_default=""),
        sa.CheckConstraint("(user_id IS NULL) <> (category IS NULL)", name="ck_legal_holds_scope"),
    )
    op.create_table(
        "access_reviews",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewer_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("findings", JSONB, nullable=False, server_default="{}"),
    )

    # Histories and sign-offs are append-only; retention runs and holds are never deleted.
    op.execute("""
        CREATE FUNCTION governance_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
        END $$;
    """)
    for t in APPEND_ONLY:
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON {t} "
                   f"FOR EACH ROW EXECUTE FUNCTION governance_append_only()")
        op.execute(f"CREATE TRIGGER {t}_no_truncate BEFORE TRUNCATE ON {t} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION governance_append_only()")
    for t in ("retention_runs", "legal_holds", "privacy_requests", "privacy_incidents"):
        op.execute(f"CREATE TRIGGER {t}_no_delete BEFORE DELETE ON {t} "
                   f"FOR EACH ROW EXECUTE FUNCTION governance_append_only()")
        op.execute(f"CREATE TRIGGER {t}_no_truncate BEFORE TRUNCATE ON {t} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION governance_append_only()")


def downgrade() -> None:
    for t in ("access_reviews", "legal_holds", "retention_runs", "privacy_incident_events", "privacy_incidents",
              "uploaded_documents", "privacy_request_events", "privacy_requests", "notice_acknowledgements",
              "governance_policies"):
        op.drop_table(t)
    for f in ("governance_append_only", "uploaded_documents_guard", "governance_policies_guard"):
        op.execute(f"DROP FUNCTION IF EXISTS {f}()")
    op.execute("DROP TRIGGER audit_log_guard_row ON audit_log")
    op.execute("CREATE TRIGGER audit_log_no_update_delete BEFORE UPDATE OR DELETE ON audit_log "
               "FOR EACH ROW EXECUTE FUNCTION audit_log_append_only()")
    op.execute("DROP FUNCTION IF EXISTS audit_log_guard()")
    op.drop_index("ix_audit_log_user_action_at", "audit_log")
    for c in ("redacted_at", "details", "organisation_id"):
        op.drop_column("audit_log", c)
    op.drop_column("users", "erased_at")
    op.drop_index("ix_users_organisation_id", "users")
    op.drop_column("users", "organisation_id")
    op.drop_table("organisations")
