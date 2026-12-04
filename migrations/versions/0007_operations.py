"""Operations: worker heartbeats, de-duplicated operational alerts, and object-storage support for
uploaded privacy documents (content OR storage_key).

Backward compatible with the previous release (expand-only): it adds tables and a nullable column and
relaxes NOT NULL; the old code keeps working against this schema, so an application rollback never
needs a database downgrade.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "worker_heartbeats",
        sa.Column("name", sa.String(120), primary_key=True),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("release", sa.String(64), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_beat_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("jobs_done", sa.Integer, nullable=False, server_default="0"),
        sa.Column("jobs_failed", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_job_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "ops_alerts",
        sa.Column("key", sa.String(80), primary_key=True),
        sa.Column("severity", sa.String(12), nullable=False),
        sa.Column("message", sa.Text, nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_sent_at", sa.DateTime(timezone=True)),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("severity IN ('warning', 'critical')", name="ck_ops_alerts_severity"),
    )
    op.add_column("uploaded_documents", sa.Column("storage_key", sa.String(200)))
    op.alter_column("uploaded_documents", "content", nullable=True)
    op.create_check_constraint("ck_uploaded_documents_store", "uploaded_documents",
                               "(content IS NULL) <> (storage_key IS NULL)")


def downgrade() -> None:
    # Refuses (NOT NULL fails) if any document lives in object storage: move them back first.
    op.drop_constraint("ck_uploaded_documents_store", "uploaded_documents")
    op.alter_column("uploaded_documents", "content", nullable=False)
    op.drop_column("uploaded_documents", "storage_key")
    op.drop_table("ops_alerts")
    op.drop_table("worker_heartbeats")
