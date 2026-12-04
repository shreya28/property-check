"""Versioned matching configuration and decision history.

- matching_configs: every activated set of thresholds, with algorithm version and who/why.
  Exactly one row is active. Rows are never changed except to deactivate them.
- match_decision_history: append-only log of every change to a record's matching outcome,
  with the cause, the configuration in force and the full evidence.
- record_links gains algorithm_version and config_id, so every current decision says
  which algorithm and thresholds produced it.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

# baseline: first entry for a decision made before decisions were versioned.
CAUSES = ("baseline", "new_record", "source_changed", "related_record_changed", "config_activated",
          "review_decision", "record_removed")


def upgrade() -> None:
    op.create_table(
        "matching_configs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("algorithm_version", sa.String(16), nullable=False),
        sa.Column("thresholds", JSONB, nullable=False),
        sa.Column("config_hash", sa.String(16), nullable=False),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("activated_by", sa.String(120), nullable=False, server_default=""),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index("uq_matching_configs_one_active", "matching_configs", ["is_active"], unique=True,
                    postgresql_where=sa.text("is_active"))
    # Only is_active may change, and only from true to false; configs are never deleted.
    op.execute("""
        CREATE FUNCTION matching_configs_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
                RAISE EXCEPTION 'matching_configs rows are never deleted';
            END IF;
            IF NEW.algorithm_version IS DISTINCT FROM OLD.algorithm_version
               OR NEW.thresholds IS DISTINCT FROM OLD.thresholds
               OR NEW.config_hash IS DISTINCT FROM OLD.config_hash
               OR NEW.note IS DISTINCT FROM OLD.note
               OR NEW.activated_by IS DISTINCT FROM OLD.activated_by
               OR NEW.activated_at IS DISTINCT FROM OLD.activated_at
               OR (NEW.is_active AND NOT OLD.is_active) THEN
                RAISE EXCEPTION 'matching_configs rows are immutable (only deactivation is allowed)';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute("CREATE TRIGGER matching_configs_immutable BEFORE UPDATE OR DELETE ON matching_configs "
               "FOR EACH ROW EXECUTE FUNCTION matching_configs_guard()")
    op.execute("CREATE TRIGGER matching_configs_no_truncate BEFORE TRUNCATE ON matching_configs "
               "FOR EACH STATEMENT EXECUTE FUNCTION matching_configs_guard()")

    op.create_table(
        "match_decision_history",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_ref", sa.String(64), nullable=False),
        sa.Column("cause", sa.String(32), nullable=False),
        sa.Column("old_status", sa.String(10)),
        sa.Column("new_status", sa.String(10)),
        sa.Column("old_property", sa.String(16)),
        sa.Column("new_property", sa.String(16)),
        sa.Column("algorithm_version", sa.String(16), nullable=False),
        sa.Column("config_id", sa.Integer, sa.ForeignKey("matching_configs.id"), nullable=False),
        sa.Column("source_version", sa.Integer),
        sa.Column("evidence", JSONB, nullable=False, server_default="{}"),
        sa.CheckConstraint("cause IN (" + ", ".join(f"'{c}'" for c in CAUSES) + ")",
                           name="ck_match_decision_history_cause"),
    )
    op.create_index("ix_match_decision_history_record", "match_decision_history", ["source", "source_ref", "id"])
    op.execute("""
        CREATE FUNCTION match_decision_history_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'match_decision_history is append-only';
        END $$;
    """)
    op.execute("CREATE TRIGGER match_decision_history_no_update_delete BEFORE UPDATE OR DELETE "
               "ON match_decision_history FOR EACH ROW EXECUTE FUNCTION match_decision_history_append_only()")
    op.execute("CREATE TRIGGER match_decision_history_no_truncate BEFORE TRUNCATE ON match_decision_history "
               "FOR EACH STATEMENT EXECUTE FUNCTION match_decision_history_append_only()")

    op.add_column("record_links", sa.Column("algorithm_version", sa.String(16), nullable=False, server_default=""))
    op.add_column("record_links", sa.Column("config_id", sa.Integer, sa.ForeignKey("matching_configs.id")))
    op.add_column("record_links", sa.Column("source_version", sa.Integer))


def downgrade() -> None:
    op.drop_column("record_links", "source_version")
    op.drop_column("record_links", "config_id")
    op.drop_column("record_links", "algorithm_version")
    op.drop_table("match_decision_history")
    op.execute("DROP FUNCTION IF EXISTS match_decision_history_append_only()")
    op.drop_table("matching_configs")
    op.execute("DROP FUNCTION IF EXISTS matching_configs_guard()")
