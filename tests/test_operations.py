"""
Milestone 5 operations: environment profiles, health/readiness/metrics, HTTPS enforcement, structured
logs without personal data, encrypted backups (create, verify, restore, tamper detection, retention),
alerts and heartbeats, object storage for documents, and the migration lock.

Backup tests need pg_dump/pg_restore of the server's major version or newer (PC_PG_BIN_DIR or PATH);
they are skipped, with the reason, when those aren't installed.
"""
import io
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet, MultiFernet
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from property_check import backup, db, docstore, observability, ops
from property_check.config import PROFILE_DIR, STRICT_ENVIRONMENTS, Settings, env_files, get_settings

from .conftest import TEST_URL


# ------------------------------------------------------------------------------ environment profiles
def test_every_environment_has_a_committed_profile_without_secrets():
    for env in ("development", "testing", "staging", "production"):
        text_ = (PROFILE_DIR / f"{env}.env").read_text()
        for line in text_.splitlines():
            if line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            secretish = any(w in key for w in ("KEY", "TOKEN", "SECRET", "PASSWORD")) or key == "PC_DATABASE_URL"
            assert not (secretish and value.strip()), f"{env}.env sets {key}"


def test_strict_environments_never_read_dotenv(monkeypatch):
    monkeypatch.delenv("PC_SECRETS_NO_DOTENV", raising=False)
    assert ".env" in env_files("development")
    for env in STRICT_ENVIRONMENTS:
        files = env_files(env)
        assert ".env" not in files and files[0].endswith(f"{env}.env")


def test_staging_and_production_profiles_are_strict():
    from dotenv import dotenv_values
    for env in ("staging", "production"):
        values = dotenv_values(PROFILE_DIR / f"{env}.env")
        assert values["PC_COOKIE_SECURE"] == "true" and values["PC_REQUIRE_HTTPS"] == "true"
        assert values["PC_LOG_FORMAT"] == "json"


def test_testing_environment_refuses_a_database_without_test_in_its_name():
    with pytest.raises(ValueError, match="test"):
        Settings(_env_file=None, environment="testing", database_url="postgresql+psycopg://localhost/property_check")
    with pytest.raises(ValueError):
        Settings(_env_file=None, environment="qa", database_url=TEST_URL)


def test_invalid_operational_settings_are_rejected():
    with pytest.raises(ValueError):
        Settings(_env_file=None, environment="development", database_url=TEST_URL, backup_hour_utc=24)
    with pytest.raises(ValueError):
        Settings(_env_file=None, environment="development", database_url=TEST_URL, document_storage="s3")
    with pytest.raises(ValueError):
        Settings(_env_file=None, environment="development", database_url="mysql://localhost/x")


# ---------------------------------------------------------------------- health, readiness, metrics
def test_liveness_and_readiness(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert client.head("/healthz").status_code == 200
    r = client.get("/readyz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ready"
    assert body["checks"] == {"database": "ok", "migrations": "ok", "mfa_keys": "ok"}


def test_readiness_fails_closed_without_details(client, monkeypatch):
    from property_check import mfa
    monkeypatch.setattr(mfa, "available", lambda: False)
    r = client.get("/readyz")
    assert r.status_code == 503
    assert r.json()["checks"]["mfa_keys"] == "missing"
    assert "Traceback" not in r.text and "Fernet" not in r.text


def test_every_response_has_a_request_id_and_bad_incoming_ids_are_replaced(client):
    r = client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.headers["X-Request-ID"] == "abc-123"
    r = client.get("/healthz", headers={"X-Request-ID": "Ravi Sharma, B-380 Dwarka"})
    assert r.headers["X-Request-ID"] != "Ravi Sharma, B-380 Dwarka" and len(r.headers["X-Request-ID"]) == 32


def test_metrics_need_the_token_when_one_is_set(client, monkeypatch):
    client.get("/api/meta")
    monkeypatch.setenv("PC_METRICS_TOKEN", "t" * 40)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/metrics", headers={"Authorization": "Bearer " + "t" * 40})
    assert r.status_code == 200
    assert 'pc_http_requests_total{method="GET",route="/api/meta",status="401"}' in r.text   # not signed in
    assert "pc_database_up 1.0" in r.text and "pc_build_info" in r.text


def test_metrics_are_hidden_in_strict_environments_without_a_token(client, monkeypatch):
    monkeypatch.delenv("PC_METRICS_TOKEN", raising=False)
    monkeypatch.setattr(get_settings(), "environment", "staging")
    assert client.get("/metrics").status_code == 404


def test_metrics_carry_route_templates_not_values(client, signed_in):
    c, _ = signed_in("citizen")
    c.get("/api/property/P-999999", params={"purpose": "purchase"})
    from prometheus_client import generate_latest
    out = generate_latest(observability.REGISTRY).decode()
    assert 'route="/api/property/{public_id}"' in out
    assert "P-999999" not in out


# ----------------------------------------------------------------------------------- HTTPS required
def test_https_is_required_when_configured(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "require_https", True)
    r = client.get("/api/meta", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"].startswith("https://")
    r = client.post("/api/auth/login", json={"email": "x@example.test", "password": "x"})
    assert r.status_code == 403 and "HTTPS" in r.json()["detail"]
    # Health probes come from the orchestrator over plain HTTP inside the private network.
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    r = client.get("https://testserver/api/meta")
    assert r.status_code == 401          # over HTTPS the request reaches the app (and needs a sign-in)


# ----------------------------------------------------------------------------------- structured logs
def test_json_logs_have_route_templates_and_no_query_or_personal_data(client, signed_in, caplog):
    c, _ = signed_in("citizen")
    with caplog.at_level(logging.INFO, logger="property_check.access"):
        c.get("/api/search", params={"q": "B-380, Dwarka Sec-12", "purpose": "purchase"})
        c.get("/api/property/P-000001", params={"purpose": "purchase"})
    records = [r for r in caplog.records if r.name == "property_check.access"]
    assert {r.fields["route"] for r in records} >= {"/api/search", "/api/property/{public_id}"}
    fmt = observability.JsonFormatter("testing", "t1")
    for r in records:
        line = fmt.format(r)
        data = json.loads(line)
        assert data["event"] == "request" and data["env"] == "testing" and "duration_ms" in data
        for leaked in ("Dwarka", "B-380", "P-000001", "purchase", "testclient", "@"):
            assert leaked not in line, (leaked, line)


def test_json_formatter_redacts_exceptions():
    fmt = observability.JsonFormatter("testing", "t1")
    try:
        raise RuntimeError("connect to postgresql://app:hunter2secret@db/x failed")
    except RuntimeError:
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", None, exc_info=__import__("sys").exc_info())
    out = json.loads(fmt.format(rec))
    assert "hunter2secret" not in out["exc"]


# ------------------------------------------------------------------------------- encrypted backups
@pytest.fixture
def backups(tmp_path, monkeypatch, database):
    try:
        backup._bin("pg_dump")
        backup._bin("pg_restore")
    except backup.BackupError as e:
        pytest.skip(str(e))
    monkeypatch.setattr(get_settings(), "backup_dir", str(tmp_path / "backups"))
    monkeypatch.setenv("PC_BACKUP_KEY", Fernet.generate_key().decode())
    return tmp_path / "backups"


def test_stream_encryption_round_trip_detects_tampering_and_truncation():
    f = MultiFernet([Fernet(Fernet.generate_key())])
    data = bytes(range(256)) * (3 * backup.CHUNK // 256 + 17)   # several chunks plus a partial one
    enc = io.BytesIO()
    backup._encrypt_stream(io.BytesIO(data), enc, f)
    blob = enc.getvalue()
    assert data[:64] not in blob
    out = io.BytesIO()
    backup._decrypt_stream(io.BytesIO(blob), out, f)
    assert out.getvalue() == data
    flipped = bytearray(blob)
    flipped[len(blob) // 2] ^= 1
    with pytest.raises(backup.BackupError):
        backup._decrypt_stream(io.BytesIO(bytes(flipped)), io.BytesIO(), f)
    with pytest.raises(backup.BackupError, match="truncated"):
        first_chunk_end = len(backup.MAGIC) + 4 + int.from_bytes(blob[len(backup.MAGIC):len(backup.MAGIC) + 4], "big")
        backup._decrypt_stream(io.BytesIO(blob[:first_chunk_end]), io.BytesIO(), f)
    with pytest.raises(backup.BackupError, match="wrong PC_BACKUP_KEY"):
        backup._decrypt_stream(io.BytesIO(blob), io.BytesIO(), MultiFernet([Fernet(Fernet.generate_key())]))


def test_backups_refuse_to_run_unencrypted(backups, monkeypatch):
    monkeypatch.delenv("PC_BACKUP_KEY")
    with pytest.raises(backup.BackupError, match="PC_BACKUP_KEY"):
        backup.create("x")


def test_backup_create_verify_and_restore(backups):
    m = backup.create("test")
    path = backups / m["file"]
    assert m["encrypted"] and path.name.endswith(".dump.enc")
    assert (path.stat().st_mode & 0o777) == 0o600 and (backups.stat().st_mode & 0o777) == 0o700
    assert b"PGDMP" not in path.read_bytes()[:4096]          # pg_dump's header is not visible: encrypted
    assert backup.newest()["file"] == m["file"]

    v = backup.verify()
    assert v["ok"] and v["migration"] == m["migration"] and not v["missing_triggers"]
    assert v["rows"]["source_records"] > 0

    # Full restore into a new, empty database; the result matches the source row for row.
    url = make_url(TEST_URL)
    target_name = url.database + "_restore"
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{target_name}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{target_name}"'))
    target = url.set(database=target_name).render_as_string(hide_password=False)
    try:
        restored = backup.restore(m["file"], target)
        source = backup.check_database(TEST_URL)
        assert restored["rows"] == source["rows"] and restored["migration"] == source["migration"]
        with pytest.raises(backup.BackupError, match="isn't empty"):
            backup.restore(m["file"], target)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{target_name}" WITH (FORCE)'))
        admin.dispose()
    # No scratch databases left behind by verify().
    e = create_engine(url.set(database="postgres"))
    with e.connect() as c:
        assert not c.execute(text("SELECT datname FROM pg_database WHERE datname LIKE 'pc_restore_check_%'")).all()
    e.dispose()


def test_a_changed_backup_file_is_refused(backups):
    m = backup.create("tamper")
    path = backups / m["file"]
    raw = bytearray(path.read_bytes())
    raw[-10] ^= 1
    path.write_bytes(bytes(raw))
    with pytest.raises(backup.BackupError, match="checksum"):
        backup.verify(m["file"])


def test_retention_keeps_the_newest_and_drops_only_old_backups(backups, monkeypatch):
    monkeypatch.setattr(get_settings(), "backup_retention_days", 7)
    monkeypatch.setattr(get_settings(), "backup_min_keep", 2)
    backups.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    for i, age in enumerate([1, 3, 10, 20, 30]):
        name = f"{backup.PREFIX}2026010{i}T000000Z-fake.dump.enc"
        (backups / name).write_bytes(b"x")
        (backups / (name + ".json")).write_text(json.dumps(
            {"file": name, "created_at": (now - timedelta(days=age)).isoformat(), "migration": "x"}))
    assert len(backup.prune(dry_run=True)) == 3 and len(list(backups.glob("*.enc"))) == 5
    removed = backup.prune()
    assert len(removed) == 3
    left = sorted(p.name for p in backups.glob("*.enc"))
    assert len(left) == 2 and all("2026010" in n for n in left)
    # The minimum is kept even when every backup is old.
    monkeypatch.setattr(get_settings(), "backup_retention_days", 0)
    assert backup.prune() == [] and len(list(backups.glob("*.enc"))) == 2


# ---------------------------------------------------------------------------- heartbeats and alerts
@pytest.fixture
def clean_ops(database):
    def wipe():
        with db.session() as s:
            s.execute(text("DELETE FROM worker_heartbeats"))
            s.execute(text("DELETE FROM ops_alerts"))
            s.execute(text("DELETE FROM rate_counters WHERE key LIKE 'ops:%'"))
            s.commit()
    wipe()
    yield
    wipe()


def test_heartbeats_are_recorded_and_counted(clean_ops):
    ops.heartbeat("host:1:sync-worker", "sync-worker")
    ops.heartbeat("host:1:sync-worker", "sync-worker", job_ok=True)
    ops.heartbeat("host:1:sync-worker", "sync-worker", job_ok=False)
    w = ops.snapshot()["workers"][0]
    assert (w["name"], w["jobs_done"], w["jobs_failed"]) == ("host:1:sync-worker", 1, 1)
    assert w["age_seconds"] < 5


def test_alerts_fire_once_then_resolve(clean_ops):
    sent: list[str] = []
    ops.heartbeat("host:2:sync-worker", "sync-worker")
    with db.session() as s:
        s.execute(text("UPDATE worker_heartbeats SET last_beat_at = now() - interval '1 hour'"))
        s.commit()
    events = ops.check_alerts(deliver=sent.append)
    fired = [e for e in events if e["key"] == "worker_down"]
    assert fired and fired[0]["state"] == "firing" and fired[0]["severity"] == "critical"
    assert any(m.startswith("CRITICAL: No background worker") for m in sent)
    n = len(sent)
    assert not [e for e in ops.check_alerts(deliver=sent.append) if e["key"] == "worker_down"]
    assert len(sent) == n                                                       # not re-sent within the hour
    ops.heartbeat("host:2:sync-worker", "sync-worker")
    events = ops.check_alerts(deliver=sent.append)
    assert {"key": "worker_down", "state": "resolved"} in events and "RESOLVED: No background worker" in sent[-1]


def test_a_burst_of_server_errors_raises_an_alert(clean_ops, monkeypatch):
    from property_check import ratelimit
    monkeypatch.setattr(get_settings(), "alert_error_burst", 3)
    for _ in range(3):
        ratelimit.bump("ops:errors5xx", 10**9, 300)
    keys = [e["key"] for e in ops.check_alerts(deliver=lambda _t: None)]
    assert "server_errors" in keys


def test_alert_messages_have_no_personal_data(clean_ops, monkeypatch):
    monkeypatch.setattr(get_settings(), "environment", "staging")   # also checks backup age
    msgs = [m for _k, _s, m in ops._conditions()]
    assert any("backup" in m.lower() for m in msgs)
    for m in msgs:
        assert "@" not in m and "P-0" not in m


def test_webhook_must_be_https_in_strict_environments(monkeypatch):
    monkeypatch.setenv("PC_ALERT_WEBHOOK_URL", "http://hooks.example.invalid/x")
    monkeypatch.setattr(get_settings(), "environment", "production")
    assert ops.send("test") is False


def test_status_report_has_no_personal_data(clean_ops):
    data = json.loads(ops.json_status())
    assert "workers" in data and "database" in data
    assert "@" not in ops.status_report()


# ----------------------------------------------------------------------------- document storage (S3)
class FakeS3:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, dict]] = {}

    def put_object(self, Bucket, Key, Body, ContentType, **kw):
        self.objects[Key] = (Body, {"bucket": Bucket, "type": ContentType, **kw})

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key][0])}

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop(o["Key"], None)

    def head_bucket(self, Bucket):
        return {}


def test_documents_can_live_in_private_encrypted_object_storage(monkeypatch):
    fake = FakeS3()
    docstore.set_client(fake)
    try:
        monkeypatch.setattr(get_settings(), "document_storage", "s3")
        monkeypatch.setattr(get_settings(), "s3_bucket", "pc-docs-test")
        cols = docstore.put(b"%PDF-1.4 synthetic", "application/pdf")
        assert cols["content"] is None and cols["storage_key"].startswith("documents/")
        key = cols["storage_key"]
        body, meta = fake.objects[key]
        assert meta["ServerSideEncryption"] == "AES256" and meta["bucket"] == "pc-docs-test"
        assert len(key.split("/")[-1]) == 32                   # random id: no names or file names in keys

        class Doc:
            storage_key, content = key, None
        assert docstore.get(Doc) == b"%PDF-1.4 synthetic"
        assert docstore.healthy()
        docstore.delete_keys([key, None])
        assert key not in fake.objects
    finally:
        docstore.set_client(None)


def test_database_document_storage_is_the_default():
    assert docstore.put(b"abc", "text/plain") == {"content": b"abc", "storage_key": None}


# ---------------------------------------------------------------------------------------- migrations
def test_migrate_check_reports_up_to_date(database, capsys):
    from property_check.cli import main
    with pytest.raises(SystemExit) as e:
        main(["migrate", "--check"])
    assert e.value.code == 0
    assert "code expects" in capsys.readouterr().out


def test_concurrent_migrations_are_serialised_by_an_advisory_lock(database):
    from property_check.cli import migrate
    lock = create_engine(TEST_URL)
    conn = lock.connect()
    conn.execute(text("SELECT pg_advisory_lock(7302026)"))
    conn.commit()
    done = threading.Event()
    t = threading.Thread(target=lambda: (migrate(TEST_URL), done.set()), daemon=True)
    t.start()
    try:
        time.sleep(1.5)
        assert not done.is_set(), "migration ran while another holder had the migration lock"
    finally:
        conn.execute(text("SELECT pg_advisory_unlock(7302026)"))
        conn.commit()
        conn.close()
        lock.dispose()
    t.join(30)
    assert done.is_set()


def test_check_config_refuses_unsafe_strict_settings(monkeypatch, capsys):
    from property_check.cli import main
    monkeypatch.setattr(get_settings(), "environment", "staging")
    with pytest.raises(SystemExit) as e:
        main(["check-config"])
    assert e.value.code not in (0, None)


def test_dockerfile_and_compose_keep_secrets_and_the_database_private():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text()
    assert "USER 10001" in dockerfile and "HEALTHCHECK" in dockerfile
    ignore = (root / ".dockerignore").read_text().split()
    assert ".env" in ignore and "backups" in "".join(ignore)
    import yaml
    base = yaml.safe_load((root / "docker-compose.yml").read_text())
    assert "ports" not in base["services"]["db"]
    assert base["networks"]["backend"]["internal"] is True
    assert all(p.startswith("127.0.0.1:") for p in base["services"]["app"]["ports"])
    for env in ("staging", "production"):
        overlay = (root / "deploy" / f"compose.{env}.yml").read_text()
        assert "PC_ENVIRONMENT: " + env in overlay and "ports: !reset []" in overlay
