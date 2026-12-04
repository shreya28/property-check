"""
Settings come from environment variables (prefix PC_), a local .env file, or secret files mounted
by a secrets manager (PC_SECRETS_DIR, see secretstore.py). No secrets in code.

Security settings are documented in docs/SECURITY.md and checked at start-up (startup_check.py)
and by `property-check security-audit`.
"""
import os
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="PC_", extra="ignore")

    database_url: str
    environment: str = "development"          # development | production (production refuses unsafe settings)
    data_dir: str = "data/demo"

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
        if v not in ("development", "production"):
            raise ValueError("PC_ENVIRONMENT must be development or production")
        return v

    @property
    def production(self) -> bool:
        return self.environment == "production"

    @property
    def mfa_roles(self) -> frozenset[str]:
        return frozenset(r.strip() for r in self.mfa_required_roles.split(",") if r.strip())

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    # Secret files (Docker/Kubernetes secrets, a Vault or cloud secrets-manager agent) fill in any
    # setting not given as an environment variable, e.g. /run/secrets/pc_database_url.
    secrets_dir = os.environ.get("PC_SECRETS_DIR") or None
    if secrets_dir and not os.path.isdir(secrets_dir):
        secrets_dir = None
    settings = Settings(_secrets_dir=secrets_dir)
    from . import logsafe
    logsafe.register_secret(settings.database_url)
    return settings
