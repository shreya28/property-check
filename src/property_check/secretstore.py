"""
One way to read secrets, compatible with the usual production secrets managers.

For a secret NAME (e.g. "PC_ARCHIVE_KEY") the first of these that exists wins:

1. the environment variable NAME           (CI, Docker Compose, a platform's secret env vars)
2. the file named by NAME_FILE              (Docker secrets, a Vault agent template, ...)
3. PC_SECRETS_DIR/<name in lower case>      (Kubernetes secret volumes, AWS/GCP/Azure CSI drivers)
4. the local .env file                      (development only; .env is gitignored)

Values are never logged: every value read here is registered with logsafe, which masks it in
any log line. Rotation procedures are in docs/SECURITY.md.
"""
import os
from pathlib import Path

from . import logsafe

KNOWN = {
    "PC_DATABASE_URL": "Database connection (holds the database password)",
    "PC_MFA_ENCRYPTION_KEYS": "Fernet keys that encrypt two-factor secrets (newest first)",
    "PC_ARCHIVE_KEY": "Fernet key for encrypted retention archives",
    "PC_BACKUP_KEY": "Fernet key for encrypted database backups",
    "PC_MIGRATION_DATABASE_URL": "Schema-owner connection used only by `migrate` (optional)",
    "PC_METRICS_TOKEN": "Bearer token for /metrics",
    "PC_ALERT_WEBHOOK_URL": "Where alerts are sent (optional)",
    "PC_ERROR_TRACKING_DSN": "Error-tracking DSN, Sentry protocol (optional)",
    "PC_S3_ACCESS_KEY_ID": "Object storage access key (optional; prefer a platform role)",
    "PC_S3_SECRET_ACCESS_KEY": "Object storage secret key (optional; prefer a platform role)",
}


def _from_file(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _dotenv(name: str) -> str | None:
    if os.environ.get("PC_SECRETS_NO_DOTENV"):   # the test suite sets this
        return None
    from .config import STRICT_ENVIRONMENTS, current_environment
    if current_environment() in STRICT_ENVIRONMENTS:   # staging/production: never from a local file
        return None
    try:
        from dotenv import dotenv_values
        return (dotenv_values(".env").get(name) or "").strip() or None
    except Exception:
        return None


def source(name: str) -> str | None:
    """Where a secret comes from ('env', 'file', 'secrets_dir', 'dotenv') or None. Never the value."""
    if os.environ.get(name, "").strip():
        return "env"
    f = os.environ.get(name + "_FILE", "").strip()
    if f and _from_file(Path(f)):
        return "file"
    d = os.environ.get("PC_SECRETS_DIR", "").strip()
    if d and _from_file(Path(d) / name.lower()):
        return "secrets_dir"
    if _dotenv(name):
        return "dotenv"
    return None


def get(name: str) -> str | None:
    value = os.environ.get(name, "").strip() or None
    if value is None:
        f = os.environ.get(name + "_FILE", "").strip()
        value = _from_file(Path(f)) if f else None
    if value is None:
        d = os.environ.get("PC_SECRETS_DIR", "").strip()
        value = _from_file(Path(d) / name.lower()) if d else None
    if value is None:
        value = _dotenv(name)
    if value:
        logsafe.register_secret(value)
    return value
