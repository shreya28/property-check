"""
Database backups: `property-check backup create | list | verify | restore | prune | schedule`.

- Logical backups with pg_dump (custom format), streamed through encryption to PC_BACKUP_DIR.
  Unlogged tables (rate-limit counters) are dumped without data.
- Encryption: PC_BACKUP_KEY (Fernet; comma-separated, newest first, for rotation). The stream is cut
  into 1 MiB chunks; each chunk is a Fernet token over (chunk index, last-chunk flag, data), so a
  backup can't be truncated, reordered or altered without detection. Staging and production refuse
  to write unencrypted backups.
- Each backup has a JSON manifest: time, migration revision, release, size and SHA-256 of the
  encrypted file. No host names, user names or passwords.
- Files are created owner-only (0600, directory 0700).
- `verify` restores into a throwaway database on the same server and checks it; `restore` only
  writes into an empty database (restore to a new database, check, then switch the app over;
  see docs/DEPLOYMENT.md). Nothing here can overwrite the live database.
- Point-in-time recovery needs WAL archiving, which these logical dumps don't replace: use the
  managed database's PITR, or pgBackRest / WAL-G on self-hosted PostgreSQL (docs/DEPLOYMENT.md).
"""
import hashlib
import json
import logging
import os
import secrets
import shutil
import struct
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from . import secretstore
from .config import get_settings

log = logging.getLogger("property_check.backup")
MAGIC = b"PCBK1\n"
CHUNK = 1024 * 1024
PREFIX = "pc-backup-"
KEY_NAME = "PC_BACKUP_KEY"


class BackupError(Exception):
    pass


# ------------------------------------------------------------------------------------ helpers
def _bin(name: str) -> str:
    d = get_settings().pg_bin_dir
    if d:
        p = Path(d) / name
        if p.exists():
            return str(p)
    found = shutil.which(name)
    if not found:
        raise BackupError(f"{name} not found. Install the PostgreSQL client tools (same major version as the "
                          "server or newer) or set PC_PG_BIN_DIR.")
    return found


def _libpq_env(url: str) -> dict:
    """Connection details for pg_dump/pg_restore as libpq variables, so the password never appears in
    a command line (visible to other users through ps)."""
    u = make_url(url)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    for var, val in (("PGHOST", u.host), ("PGPORT", u.port), ("PGUSER", u.username),
                     ("PGPASSWORD", u.password), ("PGDATABASE", u.database)):
        if val:
            env[var] = str(val)
    for k, v in (u.query or {}).items():
        if k in ("sslmode", "sslrootcert", "sslcert", "sslkey", "connect_timeout"):
            env["PG" + k.upper()] = v if isinstance(v, str) else v[0]
    env["PGAPPNAME"] = "property-check-backup"
    return env


def _dir() -> Path:
    d = Path(get_settings().backup_dir)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except PermissionError:
        pass
    return d


def _fernet() -> MultiFernet | None:
    raw = secretstore.get(KEY_NAME) or ""
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        return None
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except ValueError as e:
        raise BackupError("PC_BACKUP_KEY is malformed (generate one with `property-check backup new-key`)") from e


def new_key() -> str:
    return Fernet.generate_key().decode()


def _encrypt_stream(src, dst, f: MultiFernet) -> None:
    dst.write(MAGIC)
    index = 0
    buf = src.read(CHUNK)
    while True:
        nxt = src.read(CHUNK) if buf else b""
        final = not nxt
        token = f.encrypt(struct.pack(">QB", index, 1 if final else 0) + buf)
        dst.write(struct.pack(">I", len(token)) + token)
        if final:
            return
        buf, index = nxt, index + 1


def _decrypt_stream(src, dst, f: MultiFernet) -> None:
    if src.read(len(MAGIC)) != MAGIC:
        raise BackupError("not an encrypted Property Check backup")
    expected = 0
    while True:
        head = src.read(4)
        if len(head) < 4:
            raise BackupError("backup is truncated (no final chunk)")
        (n,) = struct.unpack(">I", head)
        token = src.read(n)
        try:
            plain = f.decrypt(token)
        except InvalidToken as e:
            raise BackupError("backup can't be decrypted: wrong PC_BACKUP_KEY or the file was altered") from e
        index, final = struct.unpack(">QB", plain[:9])
        if index != expected:
            raise BackupError("backup chunks are out of order")
        dst.write(plain[9:])
        if final:
            if src.read(1):
                raise BackupError("data after the final chunk")
            return
        expected += 1


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


# ----------------------------------------------------------------------------------- operations
def create(label: str = "manual", *, url: str | None = None, allow_unencrypted: bool = False) -> dict:
    s = get_settings()
    url = url or s.database_url
    label = "".join(c for c in label.lower() if c.isalnum() or c == "-")[:32] or "manual"
    f = _fernet()
    if f is None and (s.strict or not allow_unencrypted):
        raise BackupError("PC_BACKUP_KEY is not set. Backups are encrypted; generate a key with "
                          "`property-check backup new-key` and keep it in a secrets manager"
                          + ("." if s.strict else " (or pass --unencrypted in development)."))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d = _dir()
    name = f"{PREFIX}{stamp}-{label}.dump" + (".enc" if f else "")
    final, partial = d / name, d / (name + ".partial")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1) if url.startswith("postgresql://") else url)
    try:
        with engine.connect() as c:
            server = c.execute(text("SHOW server_version")).scalar()
            head = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()
    pg_dump = _bin("pg_dump")
    t0 = time.monotonic()
    old_umask = os.umask(0o077)
    try:
        # pg_stat_statements is monitoring state that only a superuser can create, so it isn't restorable
        # by the schema owner; the restore procedure re-creates it (docs/DEPLOYMENT.md).
        proc = subprocess.Popen([pg_dump, "--format=custom", "--no-unlogged-table-data", "--compress=6",
                                 "--exclude-extension=pg_stat_statements"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_libpq_env(url))
        with open(partial, "wb") as out:
            if f:
                _encrypt_stream(proc.stdout, out, f)
            else:
                shutil.copyfileobj(proc.stdout, out, CHUNK)
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise BackupError(f"pg_dump failed: {err.strip()[:300]}")
        os.replace(partial, final)
        version = subprocess.run([pg_dump, "--version"], capture_output=True, text=True).stdout.strip()
        manifest = {"file": name, "created_at": datetime.now(timezone.utc).isoformat(), "label": label,
                    "database": make_url(url).database, "server_version": server, "migration": head,
                    "release": s.release, "environment": s.environment, "pg_dump": version,
                    "encrypted": bool(f), "format": "pg_dump custom" + (", PCBK1 chunked Fernet" if f else ""),
                    "size_bytes": final.stat().st_size, "sha256": _sha256(final),
                    "seconds": round(time.monotonic() - t0, 2)}
        (d / (name + ".json")).write_text(json.dumps(manifest, indent=2))
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        os.umask(old_umask)
    log.info("backup created: %s (%d bytes, migration %s)", name, manifest["size_bytes"], head,
             extra={"fields": {"event": "backup_created", "size_bytes": manifest["size_bytes"]}})
    return manifest


def list_backups() -> list[dict]:
    d = Path(get_settings().backup_dir)
    if not d.is_dir():
        return []
    out = []
    for m in d.glob(PREFIX + "*.json"):
        try:
            data = json.loads(m.read_text())
            data["created_at_dt"] = datetime.fromisoformat(data["created_at"])
            data["path"] = str(d / data["file"])
            out.append(data)
        except (OSError, ValueError, KeyError):
            continue
    return sorted(out, key=lambda x: x["created_at_dt"], reverse=True)


def newest() -> dict | None:
    items = list_backups()
    return items[0] if items else None


def _manifest_for(path: Path) -> dict:
    m = path.with_name(path.name + ".json")
    if not m.exists():
        raise BackupError(f"no manifest next to {path.name}")
    return json.loads(m.read_text())


def _resolve(name_or_path: str) -> Path:
    p = Path(name_or_path)
    if not p.exists():
        p = Path(get_settings().backup_dir) / name_or_path
    if not p.exists():
        raise BackupError(f"backup {name_or_path} not found")
    return p


def _restore_into(path: Path, target_url: str, manifest: dict) -> None:
    if _sha256(path) != manifest["sha256"]:
        raise BackupError("checksum mismatch: the backup file was changed or damaged")
    pg_restore = _bin("pg_restore")
    proc = subprocess.Popen([pg_restore, "--no-owner", "--no-privileges", "--exit-on-error",
                             "--single-transaction", "--dbname", make_url(target_url).database or ""],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=_libpq_env(target_url))
    try:
        with open(path, "rb") as fh:
            if manifest.get("encrypted"):
                f = _fernet()
                if f is None:
                    raise BackupError("PC_BACKUP_KEY is needed to restore an encrypted backup")
                _decrypt_stream(fh, proc.stdin, f)
            else:
                shutil.copyfileobj(fh, proc.stdin, CHUNK)
        proc.stdin.close()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    err = proc.stderr.read().decode(errors="replace")
    if proc.wait() != 0:
        raise BackupError(f"pg_restore failed: {err.strip()[:400]}")


def _table_count(url: str) -> int:
    e = create_engine(url)
    try:
        with e.connect() as c:
            return c.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")).scalar()
    finally:
        e.dispose()


def check_database(url: str) -> dict:
    """What a restored database must look like before anyone switches to it."""
    from .secaudit import REQUIRED_TRIGGERS
    e = create_engine(url)
    try:
        with e.connect() as c:
            head = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
            triggers = set(c.execute(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")).scalars())
            counts = {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar()   # fixed table names
                      for t in ("users", "source_records", "properties", "record_links", "review_decisions",
                                "audit_log")}
    finally:
        e.dispose()
    return {"migration": head, "missing_triggers": sorted(set(REQUIRED_TRIGGERS) - triggers), "rows": counts}


def restore(name_or_path: str, target_url: str) -> dict:
    """Restore into an EMPTY database (create it first). Never into one that has tables."""
    path = _resolve(name_or_path)
    manifest = _manifest_for(path)
    if _table_count(target_url):
        raise BackupError("the target database isn't empty. Restore into a new database, check it, then point "
                          "PC_DATABASE_URL at it (docs/DEPLOYMENT.md, 'Restore a backup').")
    t0 = time.monotonic()
    _restore_into(path, target_url, manifest)
    result = check_database(target_url)
    result["seconds"] = round(time.monotonic() - t0, 2)
    if result["migration"] != manifest["migration"] or result["missing_triggers"]:
        raise BackupError(f"restored database failed its checks: {result}")
    log.info("backup restored: %s", path.name, extra={"fields": {"event": "backup_restored"}})
    return result


def verify(name_or_path: str | None = None) -> dict:
    """Restore into a throwaway database on the same server, check it, drop it."""
    item = _resolve(name_or_path) if name_or_path else None
    if item is None:
        latest = newest()
        if not latest:
            raise BackupError("no backups to verify")
        item = Path(latest["path"])
    manifest = _manifest_for(item)
    base = make_url(get_settings().database_url)
    scratch = f"pc_restore_check_{secrets.token_hex(4)}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            c.execute(text(f'CREATE DATABASE "{scratch}"'))
        target = base.set(database=scratch).render_as_string(hide_password=False)
        try:
            result = restore(str(item), target)
        finally:
            with admin.connect() as c:
                c.execute(text(f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE)'))
    finally:
        admin.dispose()
    result.update(file=item.name, manifest_migration=manifest["migration"], ok=True)
    return result


def prune(*, dry_run: bool = False) -> list[str]:
    """Delete backups older than PC_BACKUP_RETENTION_DAYS, always keeping the newest PC_BACKUP_MIN_KEEP."""
    s = get_settings()
    cutoff = datetime.now(timezone.utc) - timedelta(days=s.backup_retention_days)
    items = list_backups()
    doomed = [b for b in items[s.backup_min_keep:] if b["created_at_dt"] < cutoff]
    removed = []
    for b in doomed:
        p = Path(b["path"])
        if not p.name.startswith(PREFIX):
            continue
        if not dry_run:
            p.unlink(missing_ok=True)
            p.with_name(p.name + ".json").unlink(missing_ok=True)
        removed.append(p.name)
    if removed and not dry_run:
        log.info("pruned %d old backup(s)", len(removed), extra={"fields": {"event": "backup_pruned"}})
    return removed


def schedule(stop=lambda: False, sleep=time.sleep) -> None:
    """Daily backups: after PC_BACKUP_HOUR_UTC, if today's isn't there yet. Then prune. Runs until stop()."""
    from . import ops
    name = ops.worker_name("backup")
    while not stop():
        s = get_settings()
        now = datetime.now(timezone.utc)
        latest = newest()
        due = now.hour >= s.backup_hour_utc and (latest is None or latest["created_at_dt"].date() < now.date())
        ok = None
        if due:
            try:
                create("daily")
                prune()
                ok = True
            except Exception as e:
                ok = False
                log.error("scheduled backup failed: %s", str(e)[:300])
        try:
            ops.heartbeat(name, "backup", job_ok=ok)
        except Exception as e:
            log.error("backup heartbeat failed (%s)", type(e).__name__)
        sleep(60)
