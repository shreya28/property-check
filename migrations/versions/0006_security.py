"""Security hardening: two-factor authentication, session metadata and rotation, sign-in
challenges, shared rate-limit counters and SSO identity links.

The audit log stays append-only. Its redaction carve-out (migration 0005) is extended to the new
personal authentication events (failed two-factor codes, rate-limit hits, suspicious sessions and
similar), so retention can treat them like other sign-in events. Administrative security actions
(two-factor resets, role changes, session revocations) can never be redacted.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

OLD_REDACTABLE = ("search", "search_denied", "view_report", "report_denied", "login", "login_failed", "logout")
# Must match governance.CATEGORIES (auth_events) and security.AUTH_EVENT_ACTIONS.
NEW_AUTH = ("mfa_failed", "mfa_recovery_used", "login_sso", "sso_failed", "session_suspicious", "rate_limited",
            "access_denied_burst", "credential_stuffing", "unusual_search", "unusual_reports", "account_locked",
            "admin_route_denied")


def _guard(actions) -> str:
    return f"""
        CREATE OR REPLACE FUNCTION audit_log_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND coalesce(current_setting('pc.redaction', true), '') ~ '^(retention|erasure):[0-9]+$'
               AND OLD.redacted_at IS NULL AND NEW.redacted_at IS NOT NULL
               AND OLD.action IN ({", ".join(repr(a) for a in actions)})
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
    """


def upgrade() -> None:
    # ------------------------------------------------------------ session metadata
    op.add_column("user_sessions", sa.Column("family_id", UUID(as_uuid=True), nullable=False,
                                             server_default=sa.text("gen_random_uuid()")))
    op.add_column("user_sessions", sa.Column("started_at", sa.DateTime(timezone=True)))
    op.add_column("user_sessions", sa.Column("last_seen_at", sa.DateTime(timezone=True)))
    op.add_column("user_sessions", sa.Column("ip", sa.String(45), nullable=False, server_default=""))
    op.add_column("user_sessions", sa.Column("user_agent", sa.String(200), nullable=False, server_default=""))
    op.add_column("user_sessions", sa.Column("auth_method", sa.String(40), nullable=False,
                                             server_default="password"))
    op.add_column("user_sessions", sa.Column("mfa_verified_at", sa.DateTime(timezone=True)))
    op.add_column("user_sessions", sa.Column("restricted", sa.String(24)))
    op.add_column("user_sessions", sa.Column("replaced_at", sa.DateTime(timezone=True)))
    op.add_column("user_sessions", sa.Column("suspicious", JSONB, nullable=False,
                                             server_default=sa.text("'[]'::jsonb")))
    op.execute("UPDATE user_sessions SET started_at = created_at, last_seen_at = created_at")
    op.create_index("ix_user_sessions_family_id", "user_sessions", ["family_id"])

    # ------------------------------------------------------------ two-factor authentication
    op.create_table(
        "user_mfa",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("secret_enc", sa.Text),
        sa.Column("pending_secret_enc", sa.Text),
        sa.Column("pending_created_at", sa.DateTime(timezone=True)),
        sa.Column("enabled_at", sa.DateTime(timezone=True)),
        sa.Column("last_step", sa.BigInteger, nullable=False, server_default="0"),
    )
    op.create_table(
        "mfa_recovery_codes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
                  index=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("used_at", sa.DateTime(timezone=True)),
    )
    # A used recovery code can never be made usable again, and a hash never changes.
    op.execute("""
        CREATE FUNCTION mfa_recovery_codes_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.code_hash IS DISTINCT FROM OLD.code_hash OR NEW.user_id IS DISTINCT FROM OLD.user_id
               OR (OLD.used_at IS NOT NULL AND NEW.used_at IS DISTINCT FROM OLD.used_at) THEN
                RAISE EXCEPTION 'recovery codes are single-use and immutable';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute("CREATE TRIGGER mfa_recovery_codes_single_use BEFORE UPDATE ON mfa_recovery_codes "
               "FOR EACH ROW EXECUTE FUNCTION mfa_recovery_codes_guard()")

    op.create_table(
        "login_challenges",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("data", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.CheckConstraint("kind IN ('mfa', 'sso')", name="ck_login_challenges_kind"),
    )

    # ------------------------------------------------------------ rate limiting
    op.create_table(
        "rate_counters",
        sa.Column("key", sa.String(200), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("count", sa.Integer, nullable=False, server_default="0"),
        prefixes=["UNLOGGED"],
    )
    op.create_index("ix_rate_counters_window_start", "rate_counters", ["window_start"])

    # ------------------------------------------------------------ SSO
    op.create_table(
        "user_identities",
        sa.Column("provider", sa.String(64), primary_key=True),
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
                  index=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
    )

    # ------------------------------------------------------------ audit log: new personal auth events
    op.execute(_guard(OLD_REDACTABLE + NEW_AUTH))


def downgrade() -> None:
    op.execute(_guard(OLD_REDACTABLE))
    op.drop_table("user_identities")
    op.drop_index("ix_rate_counters_window_start", "rate_counters")
    op.drop_table("rate_counters")
    op.drop_table("login_challenges")
    op.execute("DROP TRIGGER mfa_recovery_codes_single_use ON mfa_recovery_codes")
    op.execute("DROP FUNCTION mfa_recovery_codes_guard()")
    op.drop_table("mfa_recovery_codes")
    op.drop_table("user_mfa")
    op.drop_index("ix_user_sessions_family_id", "user_sessions")
    for c in ("suspicious", "replaced_at", "restricted", "mfa_verified_at", "auth_method", "user_agent", "ip",
              "last_seen_at", "started_at", "family_id"):
        op.drop_column("user_sessions", c)
