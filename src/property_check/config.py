"""
Settings come from, highest priority first:
1. environment variables (prefix PC_), including secrets injected by a secrets manager;
2. secret files mounted by a secrets manager (PC_SECRETS_DIR, see secretstore.py);
3. the local .env file (development and testing only; never read in staging or production);
4. the environment's profile, config/environments/<PC_ENVIRONMENT>.env (committed, no secrets).

Environments: development, testing, staging, production. Staging and production are "strict":
unsafe settings stop the app at start-up (secaudit.check_startup), and production also stays
disabled until PC_PRODUCTION_APPROVAL_REF records the infrastructure and legal approvals.

Security settings are documented in docs/SECURITY.md and checked at start-up (startup_check.py)
and by `property-check security-audit`.
"""
import os
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ENVIRONMENTS = ("development", "testing", "staging", "production")
STRICT_ENVIRONMENTS = ("staging", "production")


def _profile_dir() -> Path:
    """config/environments: PC_PROFILE_DIR if set, else the source checkout, else the working directory
    (/app in the container image, where the package itself is installed in site-packages)."""
    override = os.environ.get("PC_PROFILE_DIR", "").strip()
    if override:
        return Path(override)
    for base in (Path(__file__).resolve().parents[2], Path.cwd()):
        d = base / "config" / "environments"
        if d.is_dir():
            return d
    return Path.cwd() / "config" / "environments"


PROFILE_DIR = _profile_dir()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="PC_", extra="ignore")

    database_url: str
    environment: str = "development"          # development | testing | staging | production
    data_dir: str = "data/demo"
    release: str = "dev"                      # image tag / git SHA, set by the build (PC_RELEASE)
    # Production stays off until infrastructure and legal approvals exist: a reference to that
    # approval record (ticket, board minute) must be set, or production refuses to start.
    production_approval_ref: str = ""
    require_https: bool = False               # reject plain-http requests (strict profiles turn it on)

    # Database connections (SQLAlchemy pool per process; see docs/DEPLOYMENT.md for sizing)
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_timeout_s: int = 10
    db_pool_recycle_s: int = 1800
    db_connect_timeout_s: int = 5
    db_statement_timeout_ms: int = 15000      # long queries are cancelled instead of piling up
    db_lock_timeout_ms: int = 5000
    db_slow_query_ms: int = 500               # slower statements are logged (SQL shape only, never values)
    db_external_pooler: bool = False          # true behind PgBouncer (transaction mode): no app pool
    # PC_MIGRATION_DATABASE_URL (secret, optional): a schema-owner connection used only by `migrate`,
    # so the app itself can run as a role without DDL rights. Read through secretstore.

    # Logging and monitoring
    log_format: str = "text"                  # text | json
    log_level: str = "INFO"
    metrics_enabled: bool = True              # /metrics (Prometheus text format)
    # PC_METRICS_TOKEN (secret): bearer token for /metrics; required in staging and production.
    # PC_ALERT_WEBHOOK_URL (secret, optional): alerts are POSTed here as {"text": ...}.
    # PC_ERROR_TRACKING_DSN (secret, optional): Sentry-protocol DSN (self-hosted GlitchTip/Sentry).
    alert_check_minutes: int = 5
    alert_worker_stale_minutes: int = 10
    alert_backup_max_age_hours: int = 26
    alert_sync_failures: int = 3
    alert_error_burst: int = 20               # server errors in 5 minutes
    worker_poll_seconds: float = 5.0

    # Backups (property-check backup ...; PC_BACKUP_KEY secret encrypts them)
    backup_dir: str = "backups"
    backup_retention_days: int = 14
    backup_min_keep: int = 3
    backup_hour_utc: int = 20                 # 01:30 IST next day is quiet; scheduler runs once a day after this
    pg_bin_dir: str = ""                      # where pg_dump/pg_restore live, if not on PATH

    # Uploaded privacy-request documents: database (default) or S3-compatible object storage
    document_storage: str = "database"        # database | s3
    s3_bucket: str = ""
    s3_endpoint_url: str = ""                 # empty = AWS; set for MinIO, Ceph, R2 and other S3 APIs
    s3_region: str = "ap-south-1"
    s3_prefix: str = "documents/"
    s3_sse: str = "AES256"                    # server-side encryption header; "aws:kms" with a managed key
    # Credentials come from the platform (instance role / workload identity) or PC_S3_ACCESS_KEY_ID and
    # PC_S3_SECRET_ACCESS_KEY via secretstore.

    # Cookies and sessions
    cookie_secure: bool = True
    session_hours: int = 8                    # absolute lifetime, citizens and banks
    session_hours_privileged: int = 4         # absolute lifetime, officials and administrators
    session_idle_minutes: int = 30            # signed out after this long without a request
    session_rotate_minutes: int = 15          # the session token is replaced this often
    max_sessions_per_user: int = 5            # the oldest session is ended beyond this

    # Passwords and lockout
    max_failed_logins: int = 5
    lockout_minutes: int = 15

    # Two-factor authentication (TOTP, RFC 6238)
    mfa_required_roles: str = "official,admin"   # comma-separated; empty = optional for everyone
    mfa_issuer: str = "Property Check"
    mfa_challenge_minutes: int = 5
    mfa_max_attempts: int = 5                 # wrong codes per sign-in before starting again
    # PC_MFA_ENCRYPTION_KEYS (secret): comma-separated Fernet keys, newest first. Read through
    # secretstore, never stored on this object, so it can't end up in a repr or a log.

    # Rate limits (fixed windows, shared by every app process through PostgreSQL)
    rate_limit_enabled: bool = True
    rl_api_per_ip_minute: int = 300
    rl_login_per_ip_15min: int = 30
    rl_login_per_account_15min: int = 10
    rl_mfa_per_user_15min: int = 10
    rl_search_per_user_minute: int = 30
    rl_search_per_user_day: int = 1000
    rl_search_per_ip_minute: int = 60
    rl_report_per_user_minute: int = 60
    rl_write_per_user_minute: int = 60

    # Monitoring thresholds (security events, see security.py)
    mon_searches_per_hour: int = 150
    mon_reports_per_hour: int = 100
    mon_denied_per_10min: int = 20
    mon_stuffing_accounts_per_ip: int = 5

    # Requests
    max_body_bytes: int = 1_000_000
    max_upload_body_bytes: int = 7_400_000    # privacy request documents (5 MB file, base64 in JSON)
    max_query_bytes: int = 2048
    cors_origins: str = ""                    # comma-separated exact origins; empty = same origin only
    trusted_proxies: str = "127.0.0.1"        # passed to uvicorn forwarded_allow_ips

    @field_validator("environment")
    @classmethod
    def _env(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ENVIRONMENTS:
            raise ValueError("PC_ENVIRONMENT must be one of " + ", ".join(ENVIRONMENTS))
        return v

    @field_validator("log_format")
    @classmethod
    def _log_format(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("text", "json"):
            raise ValueError("PC_LOG_FORMAT must be text or json")
        return v

    @field_validator("log_level")
    @classmethod
    def _log_level(cls, v: str) -> str:
        v = v.strip().upper()
        if v not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError("PC_LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        return v

    @field_validator("document_storage")
    @classmethod
    def _storage(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("database", "s3"):
            raise ValueError("PC_DOCUMENT_STORAGE must be database or s3")
        return v

    @model_validator(mode="after")
    def _consistent(self):
        if not self.database_url.startswith(("postgresql+psycopg://", "postgresql://")):
            raise ValueError("PC_DATABASE_URL must be a postgresql+psycopg:// URL")
        if self.environment == "testing":
            from sqlalchemy.engine import make_url
            name = make_url(self.database_url).database or ""
            if "test" not in name:
                raise ValueError("In the testing environment the database name must contain 'test' "
                                 "(the test suite drops and recreates it)")
        for name in ("db_pool_size", "db_pool_timeout_s", "db_statement_timeout_ms", "backup_retention_days",
                     "backup_min_keep"):
            if getattr(self, name) <= 0:
                raise ValueError(f"PC_{name.upper()} must be positive")
        if not 0 <= self.backup_hour_utc <= 23:
            raise ValueError("PC_BACKUP_HOUR_UTC must be 0-23")
        if self.document_storage == "s3" and not self.s3_bucket:
            raise ValueError("PC_DOCUMENT_STORAGE=s3 needs PC_S3_BUCKET")
        return self

    @property
    def production(self) -> bool:
        return self.environment == "production"

    @property
    def strict(self) -> bool:
        """Staging and production: unsafe settings refuse to start, HTTPS is required."""
        return self.environment in STRICT_ENVIRONMENTS

    @property
    def mfa_roles(self) -> frozenset[str]:
        return frozenset(r.strip() for r in self.mfa_required_roles.split(",") if r.strip())

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


def current_environment() -> str:
    """PC_ENVIRONMENT from the process environment, else from .env, else development."""
    env = os.environ.get("PC_ENVIRONMENT", "").strip().lower()
    if not env and not os.environ.get("PC_SECRETS_NO_DOTENV"):
        try:
            from dotenv import dotenv_values
            env = (dotenv_values(".env").get("PC_ENVIRONMENT") or "").strip().lower()
        except Exception:
            env = ""
    return env or "development"


def env_files(environment: str) -> tuple[str, ...]:
    """Profile first, then .env (later files win). Strict environments never read .env."""
    files = []
    profile = PROFILE_DIR / f"{environment}.env"
    if profile.is_file():
        files.append(str(profile))
    if environment not in STRICT_ENVIRONMENTS and not os.environ.get("PC_SECRETS_NO_DOTENV"):
        files.append(".env")
    return tuple(files)


@lru_cache
def get_settings() -> Settings:
    # Secret files (Docker/Kubernetes secrets, a Vault or cloud secrets-manager agent) fill in any
    # setting not given as an environment variable, e.g. /run/secrets/pc_database_url.
    secrets_dir = os.environ.get("PC_SECRETS_DIR") or None
    if secrets_dir and not os.path.isdir(secrets_dir):
        secrets_dir = None
    settings = Settings(_secrets_dir=secrets_dir, _env_file=env_files(current_environment()) or None)
    from . import logsafe
    logsafe.register_secret(settings.database_url)
    return settings
