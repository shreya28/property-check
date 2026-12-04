#!/usr/bin/env python3
"""
Reproducible performance benchmark on synthetic data. Never point it at real data.

    .venv/bin/python tools/benchmark.py                       # 2,000 bulk properties, seed 2026
    .venv/bin/python tools/benchmark.py --properties 10000 --requests 500 --concurrency 1 8

What it does, all on this machine:
  1. drops and recreates a dedicated benchmark database (its name must contain "bench");
  2. applies migrations (timed);
  3. generates the synthetic dataset with tools/generate_demo_data.py (fixed seed, so the same input every run);
  4. ingests it and recomputes the matches (timed);
  5. counts SQL statements per request in-process (search, property page, readiness);
  6. starts the real server (uvicorn, one process) and measures HTTP latency for searches, property pages
     and health probes, sequentially and with concurrent clients;
  7. writes everything, with the machine and software versions, to reports/benchmark-<UTC time>.json.

The numbers describe this machine, this dataset and this commit only. Compare runs of the same command on
the same machine; do not quote them as production capacity. Rate limits are switched off for the benchmark
server only (it runs the development profile on 127.0.0.1); a throwaway synthetic user signs in, and its
password exists only in this process's memory.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import platform
import random
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_URL = "postgresql+psycopg://localhost/property_check_bench"


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))
    return s[k]


def summary(ms: list[float], seconds: float | None = None) -> dict:
    out = {"requests": len(ms), "mean_ms": round(statistics.fmean(ms), 2), "p50_ms": round(pct(ms, 50), 2),
           "p95_ms": round(pct(ms, 95), 2), "p99_ms": round(pct(ms, 99), 2), "max_ms": round(max(ms), 2)}
    if seconds:
        out["throughput_rps"] = round(len(ms) / seconds, 1)
    return out


def timed(fn, *a, **kw):
    t = time.perf_counter()
    r = fn(*a, **kw)
    return r, round(time.perf_counter() - t, 3)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sample_queries(data_dir: Path, n: int, seed: int) -> list[str]:
    """Addresses drawn from the generated (synthetic) deed and charge files. Addresses, not names: a citizen
    searching for a property purchase may not search by a person's name (the purpose policy refuses it)."""
    import csv
    pool: list[str] = []
    with open(data_dir / "sources" / "doris_deeds.csv", newline="") as f:
        for row in csv.DictReader(f):
            pool.append(",".join(row["property_description"].split(",")[:2]))
    with open(data_dir / "sources" / "cersai_search.csv", newline="") as f:
        for row in csv.DictReader(f):
            pool.append(",".join(row["asset_address"].split(",")[:2]))
    from property_check.search import classify
    pool = sorted({q[:120].strip() for q in pool if q.strip() and classify(q[:120].strip()) != "name"})
    rnd = random.Random(seed)
    return rnd.sample(pool, min(n, len(pool)))


def email(n: int) -> str:
    return f"bench-citizen-{n}@bench.property-check.test"


def sign_in(c, password: str, n: int = 0) -> None:
    """Log in and acknowledge the privacy notice, as a real user must before searching. One synthetic user
    per concurrent client: a user may hold only PC_MAX_SESSIONS_PER_USER sessions at once."""
    r = c.post("/api/auth/login", json={"email": email(n), "password": password})
    assert r.status_code == 200, f"login failed: {r.status_code}"
    csrf = r.json()["csrf"]
    version = c.get("/api/privacy/notice").json()["version"]
    r = c.post("/api/privacy/notice/acknowledge", json={"version": version}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, f"notice acknowledgement failed: {r.status_code}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--database-url", default=os.environ.get("PC_BENCH_DATABASE_URL", DEFAULT_URL))
    ap.add_argument("--properties", type=int, default=2000, help="bulk synthetic properties to generate")
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--requests", type=int, default=300, help="HTTP requests per scenario and concurrency level")
    ap.add_argument("--concurrency", type=int, nargs="+", default=[1, 8])
    ap.add_argument("--keep", action="store_true", help="keep the benchmark database afterwards")
    args = ap.parse_args()

    url = make_url(args.database_url)
    if not url.database or "bench" not in url.database:
        sys.exit("Refusing: the benchmark database name must contain 'bench' (it is dropped and recreated).")
    os.chdir(ROOT)
    os.environ.update({"PC_DATABASE_URL": args.database_url, "PC_ENVIRONMENT": "development",
                       "PC_COOKIE_SECURE": "false", "PC_RATE_LIMIT_ENABLED": "false", "PC_SECRETS_NO_DOTENV": "1",
                       "PC_LOG_LEVEL": "WARNING", "PC_SSO_CONFIG": str(ROOT / "tests" / "no-sso.toml")})
    from cryptography.fernet import Fernet
    os.environ["PC_MFA_ENCRYPTION_KEYS"] = Fernet.generate_key().decode()   # throwaway, this run only
    for k in ("PC_MIGRATION_DATABASE_URL", "PC_METRICS_TOKEN"):
        os.environ.pop(k, None)

    from property_check import db
    from property_check.api import create_app
    from property_check.auth import hash_password
    from property_check.cli import migrate
    from property_check.config import get_settings
    from property_check.models import User
    from property_check.pipeline import ingest, recompute

    get_settings.cache_clear()
    result: dict = {"started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "parameters": {k: v for k, v in vars(args).items() if k != "database_url"}}

    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{url.database}"'))
        pg_version = c.scalar(text("SHOW server_version"))
    admin.dispose()

    timings: dict = {}
    db.configure(args.database_url)
    _, timings["migrate_s"] = timed(migrate, args.database_url)

    with tempfile.TemporaryDirectory(prefix="pc-bench-") as tmp:
        data_dir = Path(tmp)
        _, timings["generate_synthetic_data_s"] = timed(
            subprocess.run, [sys.executable, "-I", str(ROOT / "tools" / "generate_demo_data.py"), str(data_dir),
                             str(args.properties), str(args.seed)], check=True, stdout=subprocess.DEVNULL)
        rows = {p.name: sum(1 for _ in open(p)) - 1 for p in sorted((data_dir / "sources").glob("*.csv"))}
        with db.session() as s:
            _, timings["ingest_and_match_s"] = timed(ingest, s, data_dir)
        with db.session() as s:
            _, timings["recompute_all_matches_s"] = timed(recompute, s, cause="benchmark")
            s.commit()
        queries = sample_queries(data_dir, 200, args.seed)
    result["dataset"] = {"source_rows": rows, "total_source_rows": sum(rows.values())}
    result["batch"] = timings

    with db.engine().connect() as c:
        counts = {t: c.scalar(text(f"SELECT count(*) FROM {t}")) for t in ("source_records", "properties")
                  if c.scalar(text("SELECT to_regclass(:t)"), {"t": t})}
        result["dataset"]["tables"] = counts
        result["dataset"]["database_bytes"] = c.scalar(text("SELECT pg_database_size(current_database())"))

    password = secrets.token_urlsafe(24)
    with db.session() as s:
        for n in range(max(args.concurrency) + 1):
            s.add(User(email=email(n), display_name=f"Benchmark Citizen {n} (synthetic)",
                       role="citizen", password_hash=hash_password(password)))
        s.commit()

    # SQL statements per request, counted in-process.
    import warnings
    with warnings.catch_warnings():   # a deprecation notice from starlette's test client, not ours
        warnings.simplefilter("ignore")
        from fastapi.testclient import TestClient
    stmt_count = [0]
    event.listen(db.engine(), "before_cursor_execute", lambda *a: stmt_count.__setitem__(0, stmt_count[0] + 1))
    tc = TestClient(create_app())
    sign_in(tc, password)
    per: dict[str, list[int]] = {"search": [], "property": [], "readyz": []}
    detail_ids: list[str] = []
    for q in queries[:30]:
        stmt_count[0] = 0
        r = tc.get("/api/search", params={"q": q, "purpose": "purchase"})
        assert r.status_code == 200, f"search failed: {r.status_code} {r.text[:200]}"
        per["search"].append(stmt_count[0])
        if r.status_code == 200:
            for hit in (r.json().get("results") or [])[:1]:
                if hit.get("pid"):
                    detail_ids.append(hit["pid"])
    for pid in detail_ids[:20]:
        stmt_count[0] = 0
        tc.get(f"/api/property/{pid}", params={"purpose": "purchase"})
        per["property"].append(stmt_count[0])
    for _ in range(5):
        stmt_count[0] = 0
        tc.get("/readyz")
        per["readyz"].append(stmt_count[0])
    result["sql_statements_per_request"] = {k: {"mean": round(statistics.fmean(v), 1), "max": max(v)}
                                            for k, v in per.items() if v}
    tc.close()
    db.dispose()

    # HTTP latency against the real server.
    port = free_port()
    server = subprocess.Popen([sys.executable, "-m", "property_check.cli", "serve", "--host", "127.0.0.1",
                               "--port", str(port)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while True:
            try:
                if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.time() > deadline or server.poll() is not None:
                sys.exit("server did not start: " + (server.stderr.read().decode()[-2000:] if server.stderr else ""))
            time.sleep(0.2)

        def client(n: int = 0) -> httpx.Client:
            c = httpx.Client(base_url=base, timeout=30)
            sign_in(c, password, n)
            return c

        scenarios = {
            "search": lambda c, i: c.get("/api/search", params={"q": queries[i % len(queries)], "purpose": "purchase"}),
            "property_page": lambda c, i: c.get(f"/api/property/{detail_ids[i % len(detail_ids)]}",
                                                params={"purpose": "purchase"}),
            "healthz": lambda c, i: c.get("/healthz"),
            "readyz": lambda c, i: c.get("/readyz"),
        }
        if not detail_ids:
            scenarios.pop("property_page")
        http: dict = {}
        failed: list[str] = []
        warm = client()
        for i in range(20):
            scenarios["search"](warm, i)
        warm.close()
        for name, call in scenarios.items():
            for conc in args.concurrency:
                clients = [client(n + 1) for n in range(conc)]
                lat: list[float] = []
                errors = 0
                codes: dict[int, int] = {}

                def worker(k: int) -> None:
                    nonlocal errors
                    c = clients[k % conc]
                    t = time.perf_counter()
                    r = call(c, k)
                    lat.append((time.perf_counter() - t) * 1000)
                    codes[r.status_code] = codes.get(r.status_code, 0) + 1
                    if r.status_code >= 400:
                        errors += 1

                t0 = time.perf_counter()
                with cf.ThreadPoolExecutor(conc) as ex:
                    list(ex.map(worker, range(args.requests)))
                elapsed = time.perf_counter() - t0
                for c in clients:
                    c.close()
                http[f"{name}@c{conc}"] = summary(lat, elapsed) | {"errors": errors, "status_codes": codes}
                if errors:
                    failed.append(f"{name}@c{conc}: {errors} of {args.requests} requests failed")
        result["http"] = http
    finally:
        server.terminate()
        server.wait(timeout=20)

    if not args.keep:
        admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        admin.dispose()

    rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                                capture_output=True, text=True).stdout.strip())
    result["environment"] = {"git_commit": rev + ("+uncommitted" if dirty else ""), "python": platform.python_version(),
                             "postgresql": pg_version, "os": f"{platform.system()} {platform.release()}",
                             "machine": platform.machine(), "cpu_count": os.cpu_count(),
                             "server": "uvicorn, 1 process, same machine as the client and database"}
    result["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = ROOT / "reports" / f"benchmark-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    print(f"\nwritten to {out.relative_to(ROOT)}")
    if failed:   # latency of failed requests is meaningless: say so loudly
        sys.exit("ERRORS during the benchmark, results are not valid:\n  " + "\n  ".join(failed))


if __name__ == "__main__":
    main()
