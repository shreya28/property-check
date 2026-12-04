"""API usage and cost tracking; quota_exceeded source status.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

OLD = ("never_synced", "ok", "running", "failed", "auth_failed", "schema_changed", "disabled", "not_configured")
NEW = OLD + ("quota_exceeded",)


def _in(values):
    return "status IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "api_usage",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("period", sa.String(7), nullable=False),
        sa.Column("calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("failed_calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("blocked_calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("records", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cost_paise", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("last_call_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("provider", "period", name="uq_api_usage_period"),
        sa.CheckConstraint("calls >= 0 AND records >= 0 AND cost_paise >= 0", name="ck_api_usage_non_negative"),
    )
    op.drop_constraint("ck_source_status_status", "source_status", type_="check")
    op.create_check_constraint("ck_source_status_status", "source_status", _in(NEW))


def downgrade() -> None:
    op.execute("UPDATE source_status SET status = 'failed' WHERE status = 'quota_exceeded'")
    op.drop_constraint("ck_source_status_status", "source_status", type_="check")
    op.create_check_constraint("ck_source_status_status", "source_status", _in(OLD))
    op.drop_table("api_usage")
