"""
Security configuration checks, shared by start-up and `property-check security-audit`.

Findings say what is wrong and how to fix it. They never contain a secret's value: secrets are
reported only as present/absent/malformed and where they come from (env, file, secrets dir).

At start-up (check_startup) staging and production (PC_ENVIRONMENT=staging|production) refuse to
start with any HIGH finding; development and testing only log them. Production additionally refuses
to start until PC_PRODUCTION_APPROVAL_REF records the infrastructure and legal approvals.
"""
import json
import os
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass
from importlib import metadata
from pathlib import Path
from urllib.parse import urlparse

from . import secretstore
from .config import Settings, get_settings

HIGH, MEDIUM, LOW, INFO = "high", "medium", "low", "info"
ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2, INFO: 3}
# Oldest versions without known security advisories that affect this app, at the time of writing.
# `security-audit --online` asks pip-audit (OSV / PyPI advisory data) for the current picture.
MIN_VERSIONS = {"cryptography": "43.0.1", "starlette": "0.40.0", "fastapi": "0.115.0", "jinja2": "3.1.4",
                "python-multipart": "0.0.18", "h11": "0.16.0", "urllib3": "2.2.2", "idna": "3.7",
                "pyjwt": "2.10.0", "sqlalchemy": "2.0.30", "uvicorn": "0.30.0", "argon2-cffi": "23.1.0"}
REQUIRED_TRIGGERS = ("audit_log_guard_row", "audit_log_no_truncate", "source_records_no_rewrite",
                     "mfa_recovery_codes_single_use")


@dataclass
class Finding:
    severity: str
    area: str
    message: str
    fix: str = ""


def _ver(v: str) -> tuple:
    out = []
    for part in v.replace("-", ".").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out)


def config_findings(s: Settings | None = None) -> list[Finding]:
    s = s or get_settings()
    f: list[Finding] = []
    prod = s.strict          # staging and production get production-grade checks
    add = f.append
    if not prod:
        add(Finding(INFO, "environment", f"Running in {s.environment} mode: unsafe settings only produce warnings.",
                    "Set PC_ENVIRONMENT=staging or production in any deployed environment."))
    if s.production and not s.production_approval_ref.strip():
        add(Finding(HIGH, "environment", "Production is not approved: PC_PRODUCTION_APPROVAL_REF is empty.",
                    "Production stays disabled until infrastructure and legal approvals exist; then record their "
                    "reference (docs/DEPLOYMENT.md)."))
    if s.production and "demo" in Path(s.data_dir).parts:
        add(Finding(HIGH, "data", "Production points at the synthetic demo dataset (PC_DATA_DIR).",
                    "Production must only load authorised source data."))
    if prod and not s.require_https:
        add(Finding(HIGH, "transport", "PC_REQUIRE_HTTPS is off: plain-http requests are served.",
                    "Set PC_REQUIRE_HTTPS=true and terminate TLS at the proxy."))
    if prod and s.log_level == "DEBUG":
        add(Finding(MEDIUM, "logging", "PC_LOG_LEVEL is DEBUG.", "Use INFO in staging and production."))
    if prod and s.metrics_enabled and not secretstore.source("PC_METRICS_TOKEN"):
        add(Finding(MEDIUM, "monitoring", "PC_METRICS_TOKEN is not set, so /metrics is switched off.",
                    "Set a long random token in the secrets manager and give it to the metrics scraper."))
    if prod and not secretstore.source("PC_ALERT_WEBHOOK_URL"):
        add(Finding(LOW, "monitoring", "PC_ALERT_WEBHOOK_URL is not set: alerts are only written to the logs.",
                    "Point it at the team's chat or paging webhook."))
    if secretstore.source("PC_BACKUP_KEY"):
        from . import backup
        try:
            backup._fernet()
        except backup.BackupError:
            add(Finding(HIGH, "secrets", "PC_BACKUP_KEY is malformed.",
                        "Generate one with `property-check backup new-key`."))
    elif prod:
        add(Finding(HIGH, "backups", "PC_BACKUP_KEY is not set, so backups can't be made (they must be encrypted).",
                    "Generate one with `property-check backup new-key` and store it in the secrets manager, "
                    "and a copy offline: without it, backups can't be restored."))
    if not s.cookie_secure:
        add(Finding(HIGH if prod else MEDIUM, "cookies", "Session cookies are sent over plain HTTP "
                    "(PC_COOKIE_SECURE=false).", "Serve over HTTPS and set PC_COOKIE_SECURE=true."))
    if not s.rate_limit_enabled:
        add(Finding(HIGH if prod else MEDIUM, "rate limiting", "Rate limiting is turned off.",
                    "Set PC_RATE_LIMIT_ENABLED=true."))
    for name in ("rl_api_per_ip_minute", "rl_login_per_ip_15min", "rl_login_per_account_15min",
                 "rl_search_per_user_minute", "rl_mfa_per_user_15min"):
        if getattr(s, name) <= 0:
            add(Finding(MEDIUM, "rate limiting", f"PC_{name.upper()} is 0, so that limit is off.",
                        "Set a positive limit."))
    roles = s.mfa_roles
    if "admin" not in roles:
        add(Finding(HIGH if prod else MEDIUM, "two-factor", "Administrators are not required to use two-factor "
                    "authentication.", "Include admin in PC_MFA_REQUIRED_ROLES."))
    if "official" not in roles:
        add(Finding(MEDIUM, "two-factor", "Officials are not required to use two-factor authentication.",
                    "Include official in PC_MFA_REQUIRED_ROLES."))
    unknown = roles - {"citizen", "bank", "official", "admin"}
    if unknown:
        add(Finding(MEDIUM, "two-factor", f"Unknown roles in PC_MFA_REQUIRED_ROLES: {', '.join(sorted(unknown))}.",
                    "Use citizen, bank, official or admin."))
    from . import mfa
    src = secretstore.source(mfa.KEY_NAME)
    if src is None:
        add(Finding(HIGH if (prod or roles) else LOW, "secrets", "PC_MFA_ENCRYPTION_KEYS is not set, so nobody "
                    "can set up two-factor authentication.",
                    "Generate one with `property-check security new-mfa-key` and store it in a secrets manager."))
    elif not mfa.available():
        add(Finding(HIGH, "secrets", f"PC_MFA_ENCRYPTION_KEYS (from {src}) is malformed.",
                    "Each comma-separated key must be a Fernet key from `property-check security new-mfa-key`."))
    elif src == "dotenv" and prod:
        add(Finding(MEDIUM, "secrets", "PC_MFA_ENCRYPTION_KEYS comes from the .env file.",
                    "In production, provide it from a secrets manager (environment, *_FILE or PC_SECRETS_DIR)."))
    if secretstore.source("PC_ARCHIVE_KEY"):
        try:
            from cryptography.fernet import Fernet
            Fernet((secretstore.get("PC_ARCHIVE_KEY") or "").encode())
        except ValueError:
            add(Finding(HIGH, "secrets", "PC_ARCHIVE_KEY is malformed.",
                        "Generate one with `property-check privacy archive-key`."))
    else:
        add(Finding(LOW, "secrets", "PC_ARCHIVE_KEY is not set: retention rules that archive will refuse to run.",
                    "Set it if the privacy policy uses archive_redact or archive_delete."))
    if s.session_hours > 12:
        add(Finding(MEDIUM, "sessions", f"Sessions last {s.session_hours} hours.", "Use 12 hours or less."))
    if s.session_hours_privileged > 8:
        add(Finding(MEDIUM, "sessions", f"Official and administrator sessions last {s.session_hours_privileged} "
                    "hours.", "Use 8 hours or less."))
    if s.session_idle_minutes > 60:
        add(Finding(LOW, "sessions", f"Idle timeout is {s.session_idle_minutes} minutes.", "Use 60 or less."))
    if s.session_rotate_minutes > 60 or s.session_rotate_minutes <= 0:
        add(Finding(LOW, "sessions", "Session tokens are rotated rarely or never.", "Use 5 to 60 minutes."))
    if s.max_failed_logins > 10:
        add(Finding(MEDIUM, "passwords", f"Accounts lock only after {s.max_failed_logins} failed sign-ins.",
                    "Use 10 or fewer."))
    if s.lockout_minutes < 5:
        add(Finding(LOW, "passwords", f"Lockout lasts {s.lockout_minutes} minutes.", "Use at least 5."))
    for origin in s.cors_list:
        if origin == "*" or "*" in origin:
            add(Finding(HIGH, "CORS", "PC_CORS_ORIGINS contains a wildcard; with credentials that lets any site "
                        "read signed-in responses.", "List exact origins, or leave it empty."))
        elif not origin.startswith("https://") and prod:
            add(Finding(MEDIUM, "CORS", f"CORS origin {origin} is not HTTPS.", "Use HTTPS origins only."))
    if s.trusted_proxies.strip() == "*":
        add(Finding(MEDIUM, "proxy", "PC_TRUSTED_PROXIES is *: any client can forge its IP with X-Forwarded-For, "
                    "which weakens per-IP rate limits and the audit trail.", "List the reverse proxy's address."))
    if s.max_body_bytes > 10_000_000:
        add(Finding(LOW, "requests", "PC_MAX_BODY_BYTES is over 10 MB.", "Keep request bodies small."))
    db = urlparse(s.database_url.replace("postgresql+psycopg", "postgresql"))
    host = db.hostname or ""
    if prod and host not in ("localhost", "127.0.0.1", "db", "") and "sslmode=" not in (db.query or ""):
        add(Finding(MEDIUM, "database", "The database connection doesn't require TLS.",
                    "Add ?sslmode=verify-full (or require) to PC_DATABASE_URL."))
    if prod and secretstore.source("PC_DATABASE_URL") == "dotenv":
        add(Finding(MEDIUM, "secrets", "PC_DATABASE_URL (which holds the database password) comes from .env.",
                    "Provide it from a secrets manager in production."))
    from . import sso
    try:
        cfg = sso.load()
        for p in cfg.providers.values():
            if p.unavailable:
                add(Finding(INFO, "SSO", f"Provider {p.id}: {p.unavailable}"))
            elif cfg.enabled and p.enabled and not secretstore.source(p.client_secret_env):
                add(Finding(MEDIUM, "SSO", f"Provider {p.id} is enabled but {p.client_secret_env} is not set.",
                            "Store the client secret in a secrets manager."))
        if not cfg.enabled:
            add(Finding(INFO, "SSO", "Single sign-on is off (no identity provider configured)."))
    except ValueError as e:
        add(Finding(HIGH, "SSO", f"config/sso.toml is invalid: {e}", "Fix the file."))
    for name, label in ((".env", ".env"), (".dev-accounts.txt", "development account list")):
        path = Path(name)
        if path.exists():
            mode = path.stat().st_mode
            if mode & (stat.S_IRGRP | stat.S_IROTH):
                add(Finding(MEDIUM, "files", f"The {label} file can be read by other users on this machine.",
                            f"chmod 600 {name}"))
            if prod and name == ".dev-accounts.txt":
                add(Finding(HIGH, "files", "A development account list exists on a production machine.",
                            "Delete it and the accounts it lists."))
    return f


def dependency_findings() -> list[Finding]:
    f = []
    for pkg, minimum in MIN_VERSIONS.items():
        try:
            v = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            continue
        if _ver(v) < _ver(minimum):
            f.append(Finding(HIGH, "dependencies", f"{pkg} {v} is older than {minimum}, which fixes known "
                             "security issues.", f"pip install -U '{pkg}>={minimum}'"))
    return f


def pip_audit_findings() -> list[Finding]:
    """Online: run pip-audit (PyPA, free) against the installed packages."""
    try:
        r = subprocess.run([sys.executable, "-m", "pip_audit", "--format", "json", "--progress-spinner", "off",
                            "--skip-editable"], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [Finding(LOW, "dependencies", f"pip-audit couldn't run ({type(e).__name__}).",
                        "pip install pip-audit, then re-run with --online.")]
    if "No module named pip_audit" in r.stderr:
        return [Finding(LOW, "dependencies", "pip-audit isn't installed.", "pip install pip-audit")]
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return [Finding(LOW, "dependencies", "pip-audit returned no readable result (offline?).",
                        "Re-run with network access.")]
    out = []
    for dep in data.get("dependencies", []):
        for v in dep.get("vulns", []):
            fixes = ", ".join(v.get("fix_versions") or []) or "no fix released"
            out.append(Finding(HIGH, "dependencies", f"{dep['name']} {dep['version']}: {v.get('id')} "
                               f"({', '.join(v.get('aliases') or [])})".rstrip(" ()"), f"Upgrade to {fixes}."))
    if not out:
        out.append(Finding(INFO, "dependencies", f"pip-audit found no known vulnerabilities in "
                           f"{len(data.get('dependencies', []))} installed packages."))
    return out


def database_findings() -> list[Finding]:
    from sqlalchemy import func, select, text

    from . import db, mfa
    from .models import User
    s = get_settings()
    f = []
    try:
        with db.session() as session:
            names = set(session.scalars(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")).all())
            for t in REQUIRED_TRIGGERS:
                if t not in names:
                    f.append(Finding(HIGH, "database", f"Protective trigger {t} is missing.",
                                     "Run `property-check migrate`; never drop these triggers."))
            head = session.scalar(text("SELECT version_num FROM alembic_version"))
            from .cli import latest_revision
            latest = latest_revision()
            if latest and head != latest:
                f.append(Finding(HIGH, "database", f"The database is at migration {head}, not {latest}.",
                                 "Run `property-check migrate`."))
            users = session.scalars(select(User).where(User.is_active, User.erased_at.is_(None))).all()
            missing = [u for u in users if u.role in s.mfa_roles and not mfa.enabled(session, u)]
            if missing:
                f.append(Finding(MEDIUM, "two-factor", f"{len(missing)} active account(s) whose role requires "
                                 "two-factor haven't set it up yet (they can only set it up until they do).",
                                 "Ask them to sign in and set it up, or deactivate unused accounts."))
            admins = [u for u in users if u.role == "admin"]
            if len(admins) == 0:
                f.append(Finding(MEDIUM, "accounts", "There is no active administrator.",
                                 "Create one with `property-check create-user --role admin`."))
            elif len(admins) > 5:
                f.append(Finding(LOW, "accounts", f"{len(admins)} active administrators.",
                                 "Keep the number of administrators small."))
            stale = session.scalar(select(func.count()).select_from(User).where(
                User.is_active, User.erased_at.is_(None), User.role.in_(("official", "admin")),
                (User.last_login_at.is_(None)) | (User.last_login_at < func.now() - text("interval '90 days'"))))
            if stale:
                f.append(Finding(LOW, "accounts", f"{stale} official or administrator account(s) haven't signed "
                                 "in for 90 days.", "Deactivate accounts that aren't needed."))
    except Exception as e:   # report, never crash the audit
        f.append(Finding(MEDIUM, "database", f"Couldn't inspect the database ({type(e).__name__}).",
                         "Check PC_DATABASE_URL and that the database is reachable."))
    return f


def run(online: bool = False, with_db: bool = True) -> list[Finding]:
    out = config_findings() + dependency_findings()
    if with_db:
        out += database_findings()
    if online:
        out += pip_audit_findings()
    return sorted(out, key=lambda x: (ORDER[x.severity], x.area))


def report(findings: list[Finding], as_json: bool = False) -> str:
    if as_json:
        return json.dumps([asdict(x) for x in findings], indent=2)
    lines = []
    counts = {k: sum(1 for x in findings if x.severity == k) for k in ORDER}
    lines.append("Security configuration audit: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
    for x in findings:
        lines.append(f"  [{x.severity.upper():6}] {x.area}: {x.message}")
        if x.fix:
            lines.append(f"           fix: {x.fix}")
    return "\n".join(lines)


def check_startup(log) -> None:
    """Called when the app starts. Production refuses to start with HIGH findings."""
    findings = config_findings()
    high = [x for x in findings if x.severity == HIGH]
    for x in findings:
        if x.severity in (HIGH, MEDIUM):
            log.warning("security config: [%s] %s: %s", x.severity, x.area, x.message)
    if high and get_settings().strict:
        raise SystemExit(f"Refusing to start in {get_settings().environment} with unsafe settings:\n"
                         + "\n".join(f"- {x.area}: {x.message} ({x.fix})" for x in high)
                         + "\nRun `property-check security-audit` for details.")
    if os.environ.get("PC_SECRETS_DIR") and not Path(os.environ["PC_SECRETS_DIR"]).is_dir():
        log.warning("security config: PC_SECRETS_DIR is set but is not a directory")
