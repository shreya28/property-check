"""Connector framework: versioned source evidence, sync runs, rejections and source status.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""
import hashlib
import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _hash(payload: dict) -> str:
    # Must match property_check.sync.content_hash.
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def upgrade() -> None:
    op.create_table(
        "sync_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source", sa.String(16), nullable=False, index=True),
        sa.Column("connector_kind", sa.String(12), nullable=False, server_default=""),
        sa.Column("trigger", sa.String(12), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False, server_default="1"),
        sa.Column("force", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("requested_by", UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("cursor_before", sa.Text),
        sa.Column("cursor_after", sa.Text),
        sa.Column("processed", sa.Integer, nullable=False, server_default="0"),
        sa.Column("inserted", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated", sa.Integer, nullable=False, server_default="0"),
        sa.Column("unchanged", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rejected", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error_summary", sa.Text),
        sa.Column("details", JSONB, nullable=False, server_default="{}"),
        sa.CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'schema_blocked', 'skipped')",
                           name="ck_sync_runs_status"),
    )
    op.create_index("ix_sync_runs_queue", "sync_runs", ["status", "next_attempt_at"])
    op.create_table(
        "sync_rejections",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("sync_run_id", sa.Integer, sa.ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False,
                  index=True),
        sa.Column("row_number", sa.Integer),
        sa.Column("source_ref", sa.String(64), nullable=False, server_default=""),
        sa.Column("reasons", JSONB, nullable=False, server_default="{}"),
    )
    op.create_table(
        "source_status",
        sa.Column("source", sa.String(16), primary_key=True),
        sa.Column("connector_kind", sa.String(12), nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="never_synced"),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("data_as_of", sa.DateTime(timezone=True)),
        sa.Column("cursors", JSONB, nullable=False, server_default="{}"),
        sa.Column("schema_fingerprint", sa.String(64)),
        sa.Column("accepted_fields", JSONB, nullable=False, server_default="[]"),
        sa.Column("pending_schema", JSONB, nullable=False, server_default="{}"),
        sa.Column("consecutive_failures", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text),
        sa.Column("last_run_id", sa.Integer),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('never_synced', 'ok', 'running', 'failed', 'auth_failed', "
                           "'schema_changed', 'disabled', 'not_configured')", name="ck_source_status_status"),
    )

    # --- source_records: from "one row per record, overwritten" to "every version kept"
    op.drop_constraint("ck_source_records_source", "source_records", type_="check")
    op.drop_constraint("uq_source_records_ref", "source_records", type_="unique")
    for table in ("source_records", "record_links", "review_decisions"):
        op.alter_column(table, "source", type_=sa.String(16))
    op.add_column("source_records", sa.Column("normalized", JSONB))
    op.add_column("source_records", sa.Column("content_hash", sa.String(64)))
    op.add_column("source_records", sa.Column("version", sa.Integer, nullable=False, server_default="1"))
    op.add_column("source_records", sa.Column("is_latest", sa.Boolean, nullable=False, server_default=sa.true()))
    op.add_column("source_records", sa.Column("sync_run_id", sa.Integer, sa.ForeignKey("sync_runs.id")))
    op.add_column("source_records", sa.Column("source_updated_at", sa.DateTime(timezone=True)))

    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, payload FROM source_records")).all()
    for rid, payload in rows:
        conn.execute(sa.text("UPDATE source_records SET content_hash = :h, normalized = payload WHERE id = :id"),
                     {"h": _hash(payload), "id": rid})
    op.alter_column("source_records", "normalized", nullable=False)
    op.alter_column("source_records", "content_hash", nullable=False)
    op.create_unique_constraint("uq_source_records_version", "source_records",
                                ["source", "source_ref", "content_hash"])
    op.execute("CREATE UNIQUE INDEX ix_source_records_latest ON source_records (source, source_ref) "
               "WHERE is_latest")
    op.create_check_constraint("ck_source_records_source", "source_records", "source ~ '^[A-Z0-9_]{2,16}$'")

    # Evidence is permanent: only the is_latest flag may change, and rows may never be deleted.
    op.execute("""
        CREATE FUNCTION source_records_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
                RAISE EXCEPTION 'source_records is permanent evidence: rows cannot be deleted';
            END IF;
            IF NEW.payload IS DISTINCT FROM OLD.payload
               OR NEW.normalized IS DISTINCT FROM OLD.normalized
               OR NEW.content_hash IS DISTINCT FROM OLD.content_hash
               OR NEW.source IS DISTINCT FROM OLD.source
               OR NEW.source_ref IS DISTINCT FROM OLD.source_ref
               OR NEW.version IS DISTINCT FROM OLD.version
               OR NEW.ingested_at IS DISTINCT FROM OLD.ingested_at THEN
                RAISE EXCEPTION 'source_records is permanent evidence: stored records cannot be changed';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute("CREATE TRIGGER source_records_no_rewrite BEFORE UPDATE OR DELETE ON source_records "
               "FOR EACH ROW EXECUTE FUNCTION source_records_immutable()")
    op.execute("CREATE TRIGGER source_records_no_truncate BEFORE TRUNCATE ON source_records "
               "FOR EACH STATEMENT EXECUTE FUNCTION source_records_immutable()")


def downgrade() -> None:
    # Going back would mean discarding stored record versions, i.e. destroying evidence.
    raise NotImplementedError("0002 can't be downgraded without deleting source evidence. Restore a backup instead.")
