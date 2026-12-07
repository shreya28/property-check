"""`property-check security-audit`, start-up checks, secrets loading and log redaction (synthetic values only)."""
import logging
from importlib import metadata

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from property_check import cli, db, logsafe, mfa, secaudit, secretstore
from property_check.config import get_settings


def _areas(findings, severity=None):
    return {(f.severity, f.area) for f in findings if severity in (None, f.severity)}


def test_cli_reports_without_printing_secret_values(capsys, monkeypatch, database):
    archive = Fernet.generate_key().decode()
    monkeypatch.setenv("PC_ARCHIVE_KEY", archive)
    mfa_key = secretstore.get(mfa.KEY_NAME)
    with pytest.raises(SystemExit):
        cli.main(["security-audit"])
    out = capsys.readouterr().out
    assert out.startswith("Security configuration audit:")
    for secret in (archive, mfa_key, get_settings().database_url):
        assert secret and secret not in out
    url = get_settings().database_url
    if "@" in url:
        assert url.split("://", 1)[1].split("@")[0].split(":")[-1] not in out
    with pytest.raises(SystemExit):
        cli.main(["security-audit", "--json", "--no-db"])
    assert '"severity"' in capsys.readouterr().out


def test_weak_settings_are_flagged(monkeypatch):
    s = get_settings()
    for field, value in (("cookie_secure", False), ("rate_limit_enabled", False), ("mfa_required_roles", "official"),
                         ("session_hours", 72), ("max_failed_logins", 50), ("cors_origins", "*"),
                         ("trusted_proxies", "*"), ("rl_login_per_ip_15min", 0)):
        monkeypatch.setattr(s, field, value)
    found = secaudit.config_findings(s)
    areas = {f.area for f in found}
    assert {"cookies", "rate limiting", "two-factor", "sessions", "passwords", "CORS", "proxy"} <= areas
    assert any(f.area == "CORS" and f.severity == secaudit.HIGH for f in found)
    assert all(f.fix for f in found if f.severity != secaudit.INFO)


def test_safe_production_settings_have_no_high_findings(monkeypatch, tmp_path):
    s = get_settings()
    monkeypatch.setattr(s, "environment", "production")
    monkeypatch.setattr(s, "cookie_secure", True)
    monkeypatch.setattr(s, "cors_origins", "")
    monkeypatch.setattr(s, "require_https", True)
    monkeypatch.setattr(s, "production_approval_ref", "SYNTHETIC-APPROVAL-1")
    monkeypatch.setattr(s, "data_dir", "/srv/authorised-sources")
    monkeypatch.setenv("PC_BACKUP_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("PC_METRICS_TOKEN", "synthetic-metrics-token-123")
    monkeypatch.chdir(tmp_path)      # no .env / dev account files here
    monkeypatch.setenv("PC_SSO_CONFIG", str(tmp_path / "missing.toml"))
    assert not [f for f in secaudit.config_findings(s) if f.severity == secaudit.HIGH]


def test_production_refuses_to_start_with_high_findings(monkeypatch, caplog):
    s = get_settings()
    monkeypatch.setattr(s, "cookie_secure", False)
    log = logging.getLogger("test-startup")
    secaudit.check_startup(log)                                   # development: warns only
    assert "Session cookies" in caplog.text
    monkeypatch.setattr(s, "environment", "production")
    with pytest.raises(SystemExit) as e:
        secaudit.check_startup(log)
    assert "Refusing to start" in str(e.value)


def test_missing_and_malformed_mfa_keys_are_flagged(monkeypatch):
    monkeypatch.setenv(mfa.KEY_NAME, "not-a-fernet-key")
    assert not mfa.available()
    assert any("malformed" in f.message for f in secaudit.config_findings())
    monkeypatch.delenv(mfa.KEY_NAME)
    found = secaudit.config_findings()
    assert any(f.severity == secaudit.HIGH and "not set" in f.message and "ENCRYPTION_KEYS" in f.message
               for f in found)
    assert "not-a-fernet-key" not in secaudit.report(found)


def test_old_dependencies_are_flagged(monkeypatch):
    real = metadata.version
    monkeypatch.setattr(secaudit.metadata, "version", lambda p: "41.0.0" if p == "cryptography" else real(p))
    found = secaudit.dependency_findings()
    assert [f.message for f in found if "cryptography" in f.message]
    assert all(f.severity == secaudit.HIGH for f in found)
    monkeypatch.setattr(secaudit.metadata, "version", real)
    assert secaudit.dependency_findings() == []          # the installed versions meet the minimums


def test_database_protections_are_checked(database):
    found = secaudit.database_findings()
    assert not [f for f in found if f.area == "database"], found   # triggers present, migrations at head
    try:
        with db.session() as s:
            s.execute(text("DROP TRIGGER mfa_recovery_codes_single_use ON mfa_recovery_codes"))
            s.commit()
        found = secaudit.database_findings()
        assert any("mfa_recovery_codes_single_use" in f.message and f.severity == secaudit.HIGH for f in found)
    finally:
        with db.session() as s:   # restore exactly as migration 0006 creates it
            s.execute(text("DROP TRIGGER IF EXISTS mfa_recovery_codes_single_use ON mfa_recovery_codes"))
            s.execute(text("CREATE TRIGGER mfa_recovery_codes_single_use BEFORE UPDATE ON "
                           "mfa_recovery_codes FOR EACH ROW EXECUTE FUNCTION mfa_recovery_codes_guard()"))
            s.commit()


def test_migration_head_is_checked(database, monkeypatch):
    monkeypatch.setattr(cli, "latest_revision", lambda: "9999_future")
    assert any("9999_future" in f.message for f in secaudit.database_findings())


def test_secret_store_precedence(monkeypatch, tmp_path):
    name = "PC_ARCHIVE_KEY"
    for v in (name, name + "_FILE", "PC_SECRETS_DIR"):
        monkeypatch.delenv(v, raising=False)
    assert secretstore.source(name) is None and secretstore.get(name) is None
    (tmp_path / "pc_archive_key").write_text("from-secrets-dir-value\n")
    monkeypatch.setenv("PC_SECRETS_DIR", str(tmp_path))
    assert (secretstore.source(name), secretstore.get(name)) == ("secrets_dir", "from-secrets-dir-value")
    f = tmp_path / "docker-secret"
    f.write_text("from-file-value-1234")
    monkeypatch.setenv(name + "_FILE", str(f))
    assert (secretstore.source(name), secretstore.get(name)) == ("file", "from-file-value-1234")
    monkeypatch.setenv(name, "from-env-value-5678")
    assert (secretstore.source(name), secretstore.get(name)) == ("env", "from-env-value-5678")


def test_secrets_and_credentials_are_masked_in_logs(monkeypatch, caplog):
    monkeypatch.setenv("PC_ARCHIVE_KEY", "synthetic-archive-secret-0001")
    secretstore.get("PC_ARCHIVE_KEY")
    log = logging.getLogger("property_check.test_redaction")
    log.addFilter(logsafe.RedactFilter())
    with caplog.at_level(logging.INFO):
        log.info("key=%s", "synthetic-archive-secret-0001")
        log.info("connect postgresql://pc:hunter2-synthetic@db:5432/pc")
        log.info('login body {"email": "a@example.test", "password": "Synthetic-Pass-99"}')
        log.info("Authorization: Bearer abc.def.ghi")
        log.info("cookie pc_session=tok123456789; other=1")
        log.info("otp=123456 client_secret=xyz987")
    out = caplog.text
    for leaked in ("synthetic-archive-secret-0001", "hunter2-synthetic", "Synthetic-Pass-99", "abc.def.ghi",
                   "tok123456789", "123456", "xyz987"):
        assert leaked not in out, leaked
    assert "a@example.test" in out and logsafe.MASK in out


def test_redaction_keeps_uvicorn_access_records_formattable(monkeypatch):
    """Regression: the filter used to set record.args=None, which made uvicorn's access formatter drop the line."""
    from uvicorn.logging import AccessFormatter
    monkeypatch.setenv("PC_ARCHIVE_KEY", "synthetic-archive-secret-0002")
    secretstore.get("PC_ARCHIVE_KEY")
    fmt = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)
    f = logsafe.RedactFilter()
    for path in ("/api/me", "/api/x?token=synthetic-archive-secret-0002"):
        rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                                ("127.0.0.1:5000", "GET", path, "1.1", 200), None)
        assert f.filter(rec)
        line = fmt.format(rec)
        assert line.startswith('127.0.0.1:5000 - "GET /api/') and " 200" in line
        assert "synthetic-archive-secret-0002" not in line
    # A message with ordinary arguments and nothing secret is left exactly as it was.
    rec = logging.LogRecord("property_check", logging.INFO, __file__, 1, "synced %d records from %s", (3, "DORIS"), None)
    f.filter(rec)
    assert rec.args == (3, "DORIS") and rec.getMessage() == "synced 3 records from DORIS"
