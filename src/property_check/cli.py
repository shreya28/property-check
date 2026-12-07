"""
Command line.

  property-check migrate [--check]               apply database migrations (--check: exit 3 if any are pending)
  property-check check-config                    validate settings for this PC_ENVIRONMENT (exit 1 if unsafe)
  property-check status [--json]                 readiness, workers, sources, sync jobs, backups, alerts
  property-check alerts check                    evaluate alert conditions now and notify (the worker also does this)
  property-check backup new-key                  print a new key for PC_BACKUP_KEY
  property-check backup create [--label L]       encrypted pg_dump into PC_BACKUP_DIR
  property-check backup list | prune [--dry-run] | verify [FILE] | schedule
  property-check backup restore FILE --target-env VAR   restore into the EMPTY database whose URL is in $VAR
  property-check ingest [--dir DIR] [--force]    import CSV files for every source, then rebuild
  property-check sync [SOURCE ...] [--force]     sync sources through their configured connectors, now
  property-check worker [--once] [--poll S]      run queued and scheduled syncs in the background
  property-check sources                         show each source's connector, status and freshness
  property-check accept-schema SOURCE            accept a blocked change to a source's fields
  property-check integrations                    check config: modes, limits, costs, processing providers
  property-check usage [--period YYYY-MM]        API calls, records and estimated cost this month
  property-check evaluate [--data DIR] [--config FILE] [--out DIR]
                                                 score matching against a labelled answer key (synthetic)
  property-check matching show                   the matching configuration in force
  property-check matching diff [--config FILE]   which stored decisions a config would change (read-only)
  property-check matching activate --note WHY [--config FILE]   switch config; every change is logged
  property-check matching history [--source S --ref R] [--limit N]   decision changes, newest first
  property-check privacy show                    the privacy policy in force (purposes, limits, retention)
  property-check privacy diff [--config FILE]    what config/privacy.toml would change
  property-check privacy activate --note WHY     make the file the policy in force (new version, audited)
  property-check privacy retention [--execute --note WHY]   preview, or apply, the retention rules
  property-check privacy archive-key             generate a key for encrypted retention archives
  property-check privacy read-archive FILE       decrypt an archive (needs PC_ARCHIVE_KEY)
  property-check org list | create --name N --kind K | assign --email E --org NAME|none
  property-check create-user --email E --name N --role R [--org NAME]   (asks for the password)
  property-check security-audit [--online] [--json] [--no-db]
                                                 check security settings, secrets, database guards and
                                                 dependencies (never prints secret values); --online runs pip-audit
  property-check security new-mfa-key            print a new key for PC_MFA_ENCRYPTION_KEYS
  property-check security rotate-mfa-keys        re-encrypt two-factor secrets with the newest key
  property-check security mfa-reset --email E --note WHY      remove a user's two-factor (they set it up again)
  property-check security unlock --email E --note WHY         clear a sign-in lockout
  property-check security revoke-sessions --email E --note WHY   end all of a user's sessions
  property-check security sessions [--email E]   list active sessions
  property-check serve [--host H] [--port P]     run the web app
"""
import argparse
import getpass
import json
import sys
from pathlib import Path

from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[2]


def project_root() -> Path:
    """Where alembic.ini and migrations/ live: the working directory (a deployed install,
    e.g. /app in the container), else the source checkout (an editable dev install)."""
    for candidate in (Path.cwd(), ROOT):
        if (candidate / "alembic.ini").exists() and (candidate / "migrations").is_dir():
            return candidate
    sys.exit("Can't find alembic.ini and migrations/. Run this from the project folder.")


def migrate(url: str | None = None) -> None:
    from alembic import command
    from alembic.config import Config
    root = project_root()
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    if url:
        cfg.attributes["url"] = url
    command.upgrade(cfg, "head")


class StripQueryFilter:
    """Access-log filter: drop query strings, which can hold search terms such as people's names."""

    def filter(self, record) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def _print_outcome(o: dict) -> None:
    print(f"{o['source']:<8} {o['status']:<15} processed={o['processed']} inserted={o['inserted']} "
          f"updated={o['updated']} unchanged={o['unchanged']} rejected={o['rejected']}"
          + (f"\n         ! {o['error']}" if o["error"] else ""))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="property-check")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_mig = sub.add_parser("migrate")
    p_mig.add_argument("--check", action="store_true", help="only report whether migrations are pending")
    sub.add_parser("check-config")
    p_st = sub.add_parser("status")
    p_st.add_argument("--json", action="store_true")
    p_al = sub.add_parser("alerts")
    p_al.add_argument("acmd", choices=["check"])
    p_bk = sub.add_parser("backup", help="encrypted database backups")
    bsub = p_bk.add_subparsers(dest="bcmd", required=True)
    bsub.add_parser("new-key")
    p_bc = bsub.add_parser("create")
    p_bc.add_argument("--label", default="manual")
    p_bc.add_argument("--unencrypted", action="store_true", help="development only")
    bsub.add_parser("list")
    p_bp = bsub.add_parser("prune")
    p_bp.add_argument("--dry-run", action="store_true")
    p_bv = bsub.add_parser("verify", help="restore into a throwaway database and check it")
    p_bv.add_argument("file", nargs="?")
    p_br = bsub.add_parser("restore", help="restore into an empty database")
    p_br.add_argument("file")
    p_br.add_argument("--target-env", required=True,
                      help="name of the environment variable holding the target database URL "
                           "(so its password never appears on a command line)")
    bsub.add_parser("schedule", help="run daily backups until stopped")
    p_ing = sub.add_parser("ingest")
    p_ing.add_argument("--dir")
    p_ing.add_argument("--force", action="store_true", help="re-read files even if unchanged")
    p_sync = sub.add_parser("sync")
    p_sync.add_argument("sources", nargs="*", help="default: every source")
    p_sync.add_argument("--force", action="store_true", help="ignore stored cursors and re-read everything")
    p_wrk = sub.add_parser("worker")
    p_wrk.add_argument("--once", action="store_true", help="drain due work, then exit")
    p_wrk.add_argument("--poll", type=float, default=None, help="seconds (default PC_WORKER_POLL_SECONDS)")
    sub.add_parser("sources")
    sub.add_parser("integrations")
    p_use = sub.add_parser("usage")
    p_use.add_argument("--period", help="YYYY-MM (IST); default: this month")
    p_acc = sub.add_parser("accept-schema")
    p_acc.add_argument("source")
    p_ev = sub.add_parser("evaluate")
    p_ev.add_argument("--data", default="data/demo", help="folder with sources/ and answer_key/")
    p_ev.add_argument("--config", help="matching config file (default config/matching.toml)")
    p_ev.add_argument("--out", default="reports", help="where to write evaluation.json and evaluation.md")
    p_ev.add_argument("--min-precision", type=float, default=None,
                      help="exit non-zero if automatic-link precision is below this (0-1)")
    p_m = sub.add_parser("matching")
    msub = p_m.add_subparsers(dest="mcmd", required=True)
    msub.add_parser("show")
    p_md = msub.add_parser("diff")
    p_md.add_argument("--config")
    p_md.add_argument("--limit", type=int, default=50)
    p_ma = msub.add_parser("activate")
    p_ma.add_argument("--config")
    p_ma.add_argument("--note", required=True, help="why the configuration is changing")
    p_mh = msub.add_parser("history")
    p_mh.add_argument("--source")
    p_mh.add_argument("--ref")
    p_mh.add_argument("--limit", type=int, default=30)
    p_pv = sub.add_parser("privacy", help="privacy policy, retention and archives")
    pvsub = p_pv.add_subparsers(dest="pcmd", required=True)
    pvsub.add_parser("show")
    p_pd = pvsub.add_parser("diff")
    p_pd.add_argument("--config", help="policy file (default config/privacy.toml)")
    p_pa = pvsub.add_parser("activate")
    p_pa.add_argument("--config")
    p_pa.add_argument("--note", required=True, help="why the policy is changing")
    p_pr = pvsub.add_parser("retention", help="preview retention; --execute applies it")
    p_pr.add_argument("--execute", action="store_true")
    p_pr.add_argument("--note", default="")
    pvsub.add_parser("archive-key", help="print a new archive encryption key (store it in a secrets manager)")
    p_ra = pvsub.add_parser("read-archive", help="decrypt an archive file and print its records")
    p_ra.add_argument("path")
    p_org = sub.add_parser("org", help="organisations")
    osub = p_org.add_subparsers(dest="ocmd", required=True)
    osub.add_parser("list")
    p_oc = osub.add_parser("create")
    p_oc.add_argument("--name", required=True)
    p_oc.add_argument("--kind", required=True, choices=["bank", "government", "law_firm", "platform", "other"])
    p_oa = osub.add_parser("assign")
    p_oa.add_argument("--email", required=True)
    p_oa.add_argument("--org", required=True, help="organisation name, or 'none'")
    p_user = sub.add_parser("create-user")
    p_user.add_argument("--email", required=True)
    p_user.add_argument("--name", required=True)
    p_user.add_argument("--role", required=True, choices=["citizen", "bank", "official", "admin"])
    p_user.add_argument("--org", help="organisation name (required for bank and official users)")
    p_sa = sub.add_parser("security-audit", help="check the security configuration")
    p_sa.add_argument("--online", action="store_true", help="also run pip-audit (needs network access)")
    p_sa.add_argument("--json", action="store_true")
    p_sa.add_argument("--no-db", action="store_true", help="skip the database checks")
    p_sec = sub.add_parser("security", help="two-factor keys, lockouts and sessions")
    secsub = p_sec.add_subparsers(dest="scmd", required=True)
    secsub.add_parser("new-mfa-key")
    secsub.add_parser("rotate-mfa-keys")
    for name in ("mfa-reset", "unlock", "revoke-sessions"):
        sp = secsub.add_parser(name)
        sp.add_argument("--email", required=True)
        sp.add_argument("--note", required=True)
    p_ss = secsub.add_parser("sessions")
    p_ss.add_argument("--email")
    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.add_argument("--with-worker", action="store_true",
                       help="also run the sync worker in a background thread (single-machine setups)")
    args = ap.parse_args(argv)

    from . import db
    from .config import get_settings

    if args.cmd == "migrate":
        if args.check:
            current, head = migration_state()
            print(f"Database at {current or 'nothing'}; code expects {head}.")
            sys.exit(0 if current == head else 3)
        migrate()
        print("Database is up to date.")
    elif args.cmd == "check-config":
        from . import secaudit
        s = get_settings()   # invalid settings raise here with a clear message
        findings = secaudit.config_findings(s)
        high = [x for x in findings if x.severity == secaudit.HIGH]
        print(f"Environment {s.environment} (release {s.release}): settings are valid.")
        print(secaudit.report([x for x in findings if x.severity in (secaudit.HIGH, secaudit.MEDIUM)]))
        sys.exit(1 if high and s.strict else 0)
    elif args.cmd == "status":
        from . import ops
        print(ops.json_status() if args.json else ops.status_report())
    elif args.cmd == "alerts":
        from . import ops
        _setup_logging()
        events = ops.check_alerts()
        print(f"{len(events)} alert change(s)." if events else "No alert changes.")
        for e in events:
            print(f"  {e['state']}: {e['key']}" + (f" ({e['severity']}): {e['message']}" if e["state"] == "firing" else ""))
    elif args.cmd == "backup":
        _backup_cmd(args)
    elif args.cmd == "ingest":
        from .pipeline import ingest
        with db.session() as s:
            result = ingest(s, args.dir or get_settings().data_dir, force=args.force)
        for o in result["sources"].values():
            _print_outcome(o)
        print(f"Rebuilt: {result['recompute']}" if result["recompute"] else "Nothing changed; no rebuild needed.")
        if any(o["status"] not in ("succeeded", "skipped") for o in result["sources"].values()):
            sys.exit(1)
    elif args.cmd == "sync":
        from .connectors import registry
        from .sync import run_sync
        names = args.sources or [s.source for s in registry.specs()]
        failed = False
        for name in names:
            try:
                registry.get(name)
            except KeyError as e:
                sys.exit(str(e))
            o = run_sync(name, trigger="cli", force=args.force)
            _print_outcome(o)
            failed |= o["status"] in ("failed", "schema_blocked")
        if failed:
            sys.exit(1)
    elif args.cmd == "worker":
        import logging
        from .sync import worker
        _setup_logging()
        stop = _stop_on_sigterm()
        worker(poll_seconds=args.poll, once=args.once, stop=stop)
    elif args.cmd == "sources":
        from .sync import overview
        with db.session() as s:
            data = overview(s)
        for src in data["sources"]:
            kind = (src["connector"] or {}).get("kind", "?")
            print(f"{src['source']:<8} {kind:<9} {src['status']:<15} records={src['records']:<6} "
                  f"last_success={src['last_success_at'] or '-'}  data_as_of={src['data_as_of'] or '-'}")
            if src["config_problem"] or src["last_error"]:
                print(f"         ! {src['config_problem'] or src['last_error']}")
    elif args.cmd == "integrations":
        from . import processing
        from .connectors import registry
        for spec in registry.specs():
            try:
                cfg = registry.config_for(spec)
                conn = registry.build_connector(spec, cfg)
                problem = None
                if conn is not None:
                    conn.check()
                elif cfg.kind == "api":
                    problem = "API mode but no base_url: stays disabled"
            except Exception as e:  # noqa: BLE001  report every config problem
                cfg, problem = None, str(e)
            lim = cfg.limits if cfg else None
            mode = {"csv": "CSV import", "api": "Authorized API", "disabled": "Disabled"}.get(cfg.kind if cfg else "", "?")
            cost = "free" if lim and not lim.is_paid else (
                f"paid: Rs {lim.cost_per_call_inr}/call, Rs {lim.cost_per_record_inr}/record, budget Rs "
                f"{lim.monthly_budget_inr}/month, approved={lim.paid_usage_approved}" if lim else "?")
            print(f"{spec.source:<8} {mode:<15} {cost}")
            if cfg and cfg.kind == "api":
                print(f"         authorization_ref: {cfg.authorization_ref or '(none)'}; limits: "
                      f"{lim.requests_per_minute}/min, {lim.monthly_call_limit} calls/month")
            if problem:
                print(f"         ! {problem}")
        print()
        for prov in processing.overview():
            where = "local" if prov["location"] == "local" else "EXTERNAL"
            print(f"{prov['kind']:<16} {prov['provider']:<16} {where:<9} {prov['licence'] or '-':<34} "
                  f"{'ready' if prov['available'] else 'unavailable'}: {prov['status']}")
    elif args.cmd == "usage":
        from .connectors import registry
        from .usage import current_period, summary
        period = args.period or current_period()
        with db.session() as s:
            for spec in registry.specs():
                try:
                    lim = registry.config_for(spec).limits
                except Exception:  # noqa: BLE001
                    lim = None
                u = summary(s, spec.source, lim, period)
                print(f"{spec.source:<8} {period}  calls={u['calls']} failed={u['failed_calls']} "
                      f"blocked={u['blocked_calls']} records={u['records']} est_cost=Rs {u['estimated_cost_inr']:,.2f}"
                      + (f"  ! {'; '.join(u['alerts'])}" if u["alerts"] else ""))
    elif args.cmd == "accept-schema":
        from .sync import accept_schema
        with db.session() as s:
            try:
                accept_schema(s, args.source.upper())
            except ValueError as e:
                sys.exit(str(e))
            s.commit()
        print(f"Accepted the new field set for {args.source.upper()}. Run a sync to import it.")
    elif args.cmd == "evaluate":
        from .evaluation import evaluate, summary_lines, write_reports
        from .matching.config import MatchingConfigError, load_file
        try:
            result = evaluate(args.data, load_file(args.config))
        except (FileNotFoundError, ValueError, MatchingConfigError) as e:
            sys.exit(str(e))
        j, m = write_reports(result, args.out)
        print("\n".join(summary_lines(result)))
        print(f"Reports: {m} and {j}")
        prec = result["linking"]["precision"]
        if args.min_precision is not None and (prec is None or prec < args.min_precision):
            sys.exit(f"Precision {prec} is below the required {args.min_precision}.")
    elif args.cmd == "matching":
        from . import pipeline
        from .matching.config import MatchingConfigError, load_file
        from .models import MatchDecisionHistory
        if args.mcmd == "show":
            with db.session() as s:
                row = pipeline.active_config(s, bootstrap=False)
            if row is None:
                print("No configuration activated yet; the first rebuild activates config/matching.toml.")
            else:
                print(f"Config {row.id} ({row.config_hash}), algorithm {row.algorithm_version}, activated "
                      f"{row.activated_at:%Y-%m-%d %H:%M} by {row.activated_by}: {row.note}")
                for k, v in row.thresholds.items():
                    print(f"  {k:<22} {v}")
            from .matching.engine import ALGORITHM_VERSION
            if row is not None and row.algorithm_version != ALGORITHM_VERSION:
                print(f"! This code is algorithm {ALGORITHM_VERSION}: re-matching is paused until a config "
                      "for it is activated.")
            return
        try:
            proposed = load_file(args.config) if args.mcmd in ("diff", "activate") else None
        except MatchingConfigError as e:
            sys.exit(str(e))
        if args.mcmd == "diff":
            with db.session() as s:
                try:
                    d = pipeline.matching_diff(s, proposed)
                except pipeline.MatchingVersionError as e:
                    sys.exit(str(e))
                s.rollback()
            cur = d["active"]
            print(f"Active:   {cur['config_hash'] if cur else '(none)'}   Proposed: {d['proposed']['config_hash']}")
            if cur:
                for k, v in d["proposed"]["thresholds"].items():
                    if cur["thresholds"].get(k) != v:
                        print(f"  {k}: {cur['thresholds'].get(k)} -> {v}")
            print(f"{len(d['changes'])} stored decisions would change"
                  + (": " + ", ".join(f"{k} x{n}" for k, n in sorted(d["summary"].items())) if d["changes"] else "."))
            for c in d["changes"][:args.limit]:
                print(f"  {c['source']:<7} {c['ref']:<24} {c['from_status']}/{c['from_property'] or '-'} -> "
                      f"{c['to_status']}/{c['to_property'] or '-'}   {c['reason']}")
        elif args.mcmd == "activate":
            with db.session() as s:
                try:
                    out = pipeline.activate_config(s, proposed, args.note)
                except (ValueError, pipeline.MatchingVersionError) as e:
                    sys.exit(str(e))
                s.commit()
            if not out["changed"]:
                print(out["message"])
            else:
                print(f"Activated config {out['config_id']} (replacing {out['previous_config_id']}). "
                      f"{out['recompute']['decisions_changed']} decisions changed; each is in the decision history.")
        elif args.mcmd == "history":
            with db.session() as s:
                q = select(MatchDecisionHistory).order_by(MatchDecisionHistory.id.desc()).limit(args.limit)
                if args.source:
                    q = q.where(MatchDecisionHistory.source == args.source.upper())
                if args.ref:
                    q = q.where(MatchDecisionHistory.source_ref == args.ref)
                for h in s.scalars(q):
                    print(f"{h.at:%Y-%m-%d %H:%M} {h.source:<7} {h.source_ref:<24} {h.cause:<23} "
                          f"{h.old_status or '-'}/{h.old_property or '-'} -> {h.new_status or '-'}/"
                          f"{h.new_property or '-'}  (algorithm {h.algorithm_version}, config {h.config_id})")
    elif args.cmd == "security-audit":
        from . import secaudit
        findings = secaudit.run(online=args.online, with_db=not args.no_db)
        print(secaudit.report(findings, as_json=args.json))
        sys.exit(1 if any(f.severity == secaudit.HIGH for f in findings) else 0)
    elif args.cmd == "security":
        _security_cmd(args)
    elif args.cmd == "privacy":
        _privacy_cmd(args)
    elif args.cmd == "org":
        _org_cmd(args)
    elif args.cmd == "create-user":
        from .auth import check_password_policy, hash_password
        from .models import Organisation, User
        email = args.email.strip().lower()
        org_id = None
        if args.role in ("bank", "official") and not args.org:
            sys.exit("Bank and official users need --org (create one with `property-check org create`).")
        if args.org:
            with db.session() as s:
                org = s.scalar(select(Organisation).where(Organisation.name == args.org))
                if org is None:
                    sys.exit(f"No organisation named {args.org!r}.")
                if args.role == "official" and org.kind != "government":
                    sys.exit("Officials must belong to a government organisation.")
                org_id = org.id
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Repeat password: "):
            sys.exit("Passwords don't match.")
        try:
            check_password_policy(password, email)
        except ValueError as e:
            sys.exit(str(e))
        with db.session() as s:
            if s.scalar(select(User).where(User.email == email)):
                sys.exit("A user with that email already exists.")
            s.add(User(email=email, display_name=args.name.strip(), role=args.role,
                       password_hash=hash_password(password), organisation_id=org_id))
            s.commit()
        print(f"Created {args.role} {email}.")
    elif args.cmd == "serve":
        import logging

        import uvicorn

        from . import observability, secaudit
        from .api import create_app
        _setup_logging()
        secaudit.check_startup(logging.getLogger("property_check"))   # staging/production refuse unsafe settings
        observability.init_error_tracking(get_settings())
        if args.with_worker:
            import threading
            from .sync import worker
            threading.Thread(target=worker, name="sync-worker", daemon=True).start()
        config = uvicorn.Config(create_app(), host=args.host, port=args.port, proxy_headers=True,
                                forwarded_allow_ips=get_settings().trusted_proxies, server_header=False,
                                date_header=False, access_log=False, log_config=None,
                                limit_concurrency=200, timeout_keep_alive=5, timeout_graceful_shutdown=20,
                                h11_max_incomplete_event_size=16384)
        server = uvicorn.Server(config)
        config.load()
        _setup_logging()        # after uvicorn's set-up, so its loggers go through our handler and redaction
        logging.getLogger("uvicorn.access").addFilter(StripQueryFilter())
        server.run()


def _setup_logging() -> None:
    from . import logsafe, observability
    from .config import get_settings
    observability.configure_logging(get_settings())
    logsafe.install()


def _stop_on_sigterm():
    """Graceful stop: finish the current job, then exit (docker stop / Kubernetes send SIGTERM)."""
    import signal
    flag = {"stop": False}

    def handler(signum, frame):
        flag["stop"] = True
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)
    return lambda: flag["stop"]


def migration_state() -> tuple[str | None, str | None]:
    from sqlalchemy import create_engine, text

    from . import secretstore
    from .config import get_settings
    url = secretstore.get("PC_MIGRATION_DATABASE_URL") or get_settings().database_url
    e = create_engine(url)
    try:
        with e.connect() as c:
            exists = c.execute(text("SELECT to_regclass('alembic_version')")).scalar()
            current = c.execute(text("SELECT version_num FROM alembic_version")).scalar() if exists else None
    finally:
        e.dispose()
    return current, latest_revision()


def _backup_cmd(args) -> None:
    import os

    from . import backup
    if args.bcmd == "new-key":   # needs no settings or database
        print(backup.new_key())
        return
    _setup_logging()
    try:
        if args.bcmd == "create":
            m = backup.create(args.label, allow_unencrypted=args.unencrypted)
            print(f"Created {m['file']} ({m['size_bytes']:,} bytes, migration {m['migration']}, "
                  f"{'encrypted' if m['encrypted'] else 'NOT encrypted'}, {m['seconds']} s).")
        elif args.bcmd == "list":
            items = backup.list_backups()
            if not items:
                print("No backups.")
            for b in items:
                print(f"{b['file']}  {b['created_at'][:19]}Z  {b['size_bytes']:>12,} B  migration {b['migration']}  "
                      f"{'encrypted' if b['encrypted'] else 'plain'}")
        elif args.bcmd == "prune":
            removed = backup.prune(dry_run=args.dry_run)
            print(("Would remove: " if args.dry_run else "Removed: ") + (", ".join(removed) or "nothing"))
        elif args.bcmd == "verify":
            r = backup.verify(args.file)
            print(f"OK: {r['file']} restored into a scratch database in {r['seconds']} s; migration {r['migration']}, "
                  f"protective triggers present, rows: " + ", ".join(f"{k} {v}" for k, v in r["rows"].items()))
        elif args.bcmd == "restore":
            target = os.environ.get(args.target_env, "")
            if not target:
                sys.exit(f"${args.target_env} is empty: put the target database URL there.")
            r = backup.restore(args.file, target)
            print(f"Restored in {r['seconds']} s; migration {r['migration']}; rows: "
                  + ", ".join(f"{k} {v}" for k, v in r["rows"].items())
                  + ". Check it, then point PC_DATABASE_URL at it (docs/DEPLOYMENT.md).")
        elif args.bcmd == "schedule":
            backup.schedule(stop=_stop_on_sigterm())
    except backup.BackupError as e:
        sys.exit(f"Backup error: {e}")


def latest_revision() -> str | None:
    """The newest migration in migrations/versions (for security-audit)."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        root = project_root()
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        return ScriptDirectory.from_config(cfg).get_current_head()
    except (SystemExit, Exception):
        return None


def _security_cmd(args) -> None:
    from . import db, mfa, security
    from .auth import revoke_all
    from .models import User, UserSession
    if args.scmd == "new-mfa-key":
        print("Add this key to the FRONT of PC_MFA_ENCRYPTION_KEYS (comma-separated, newest first) in your "
              "secrets manager, restart, then run `property-check security rotate-mfa-keys`.")
        print(mfa.new_key())
        return
    with db.session() as s:
        if args.scmd == "rotate-mfa-keys":
            try:
                n = mfa.rotate_keys(s)
            except mfa.MFAError as e:
                sys.exit(e.message)
            security.event(s, "mfa_keys_rotated", outcome=f"{n} two-factor secret(s) re-encrypted with the newest key",
                           details={"by": "cli", "rows": n})
            s.commit()
            print(f"Re-encrypted {n} two-factor secret(s). Once every app process uses the new key list, "
                  "remove the old key from PC_MFA_ENCRYPTION_KEYS.")
            return
        if args.scmd == "sessions":
            from datetime import datetime, timezone
            q = (select(UserSession, User.email).join(User, User.id == UserSession.user_id)
                 .where(UserSession.replaced_at.is_(None), UserSession.expires_at > datetime.now(timezone.utc)))
            if args.email:
                q = q.where(User.email == args.email.strip().lower())
            for sess, email in s.execute(q.order_by(UserSession.started_at)).all():
                flags = ",".join(sess.suspicious or []) or "-"
                print(f"{email:<36} {sess.family_id}  started {sess.started_at:%Y-%m-%d %H:%M}  ip {sess.ip or '-':<15} "
                      f"mfa {'yes' if sess.mfa_verified_at else 'no':<3}  flags {flags}")
            return
        u = s.scalar(select(User).where(User.email == args.email.strip().lower()))
        if u is None:
            sys.exit("No such user.")
        if args.scmd == "mfa-reset":
            mfa.disable(s, u)
            n = revoke_all(s, u.id)
            security.event(s, "mfa_reset", severity="high", query=u.email,
                           outcome=f"two-factor removed from the command line | {args.note}",
                           details={"by": "cli", "sessions_ended": n, "privilege_change": True})
            msg = f"Two-factor removed for {u.email}; {n} session row(s) ended. They must set it up at next sign-in."
        elif args.scmd == "unlock":
            u.locked_until, u.failed_logins = None, 0
            security.event(s, "user_unlocked", severity="warning", query=u.email, outcome=args.note,
                           details={"by": "cli", "privilege_change": True})
            msg = f"Unlocked {u.email}."
        else:
            n = revoke_all(s, u.id)
            security.event(s, "sessions_revoked_all", severity="warning", query=u.email,
                           outcome=f"from the command line | {args.note}", details={"by": "cli", "rows": n})
            msg = f"Ended {n} session row(s) for {u.email}."
        s.commit()
        print(msg)


def _privacy_cmd(args) -> None:
    from . import db, governance, retention
    if args.pcmd == "archive-key":
        from cryptography.fernet import Fernet
        print(Fernet.generate_key().decode())
        print("Set PC_ARCHIVE_KEY to this value in your secrets manager. Without it, archives can't be read.",
              file=sys.stderr)
        return
    if args.pcmd == "read-archive":
        try:
            for rec in retention.read_archive(args.path):
                print(json.dumps(rec, ensure_ascii=False))
        except (retention.RetentionError, OSError) as e:
            sys.exit(str(e))
        except Exception:  # noqa: BLE001  wrong key or tampered file
            sys.exit("Could not decrypt: wrong PC_ARCHIVE_KEY, or the file was changed.")
        return
    with db.session() as s:
        if args.pcmd == "show":
            policy, row = governance.active(s)
            s.commit()
            print(f"Policy version {row.version} ({row.policy_hash}), activated {row.activated_at:%Y-%m-%d %H:%M} "
                  f"by {row.activated_by}: {row.note}")
            print(f"Notice {policy.notice_version} (acknowledgement "
                  f"{'required' if policy.notice_require_acknowledgement else 'not required'})")
            for p in policy.purposes.values():
                print(f"  purpose {p.key:<13} {'on ' if p.enabled else 'off'} roles={','.join(p.roles)}"
                      f"{' orgs=' + ','.join(p.org_kinds) if p.org_kinds else ''} name_search={p.name_search}"
                      f"{' reference=required' if p.requires_reference else ''}")
            print(f"  name search: roles={','.join(policy.name_search_roles)} "
                  f"limit={policy.name_search_daily_limit}/24h")
            for k, r in policy.retention.items():
                print(f"  retention {k:<19} {r.action:<15} {r.days} days")
            return
        if args.pcmd in ("diff", "activate"):
            try:
                proposed = governance.load_file(args.config)
            except governance.PolicyError as e:
                sys.exit(str(e))
            current, row = governance.active(s)
            changes = governance.diff(current, proposed)
            if args.pcmd == "diff":
                s.rollback()
                print(f"Active: version {row.version} ({row.policy_hash})   Proposed: {proposed.policy_hash}")
                print("\n".join(f"  {c}" for c in changes) if row.policy_hash != proposed.policy_hash
                      else "  No differences.")
                return
            try:
                out = governance.activate(s, proposed, args.note)
            except governance.PolicyError as e:
                sys.exit(str(e))
            s.commit()
            print(out.get("message") or f"Activated policy version {out['version']}: " + "; ".join(out["changes"]))
            return
        if args.pcmd == "retention":
            policy, row = governance.active(s)
            try:
                run = retention.run(s, policy, row.version, execute=args.execute, note=args.note,
                                    actor=f"cli:{getpass.getuser()}")
            except retention.RetentionError as e:
                s.rollback()
                sys.exit(str(e))
            s.commit()
            print(f"Retention {'run' if args.execute else 'preview'} {run.id} under policy version {row.version}:")
            for k, r in run.results.items():
                extra = (f"done={r['done']}" if "done" in r else f"eligible={r['eligible']}")
                print(f"  {k:<19} {r['action']:<15} {r['days']:>5} days  {extra} held_back={r['held_back']} "
                      f"review_due={r['review_due']}" + (f"  archive={r['archive']['file']}" if r.get("archive") else ""))
            if not args.execute:
                print("Nothing was changed. Re-run with --execute --note \"why\" to apply.")


def _org_cmd(args) -> None:
    from . import audit, db
    from .models import Organisation, User
    with db.session() as s:
        if args.ocmd == "list":
            for o in s.scalars(select(Organisation).order_by(Organisation.name)):
                n = len(s.scalars(select(User.id).where(User.organisation_id == o.id)).all())
                print(f"{o.id:>4} {o.name:<45} {o.kind:<11} {'active' if o.is_active else 'SUSPENDED'}  users={n}")
            return
        if args.ocmd == "create":
            if s.scalar(select(Organisation).where(Organisation.name == args.name)):
                sys.exit("An organisation with that name exists.")
            o = Organisation(name=args.name, kind=args.kind)
            s.add(o)
            s.flush()
            audit.record(s, action="organisation_created", purpose="privacy_admin", query=f"organisation {o.id}",
                         outcome=f"{o.name} ({o.kind}) by cli:{getpass.getuser()}")
            s.commit()
            print(f"Created organisation {o.id}: {o.name} ({o.kind}).")
            return
        if args.ocmd == "assign":
            u = s.scalar(select(User).where(User.email == args.email.strip().lower()))
            if u is None:
                sys.exit("No such user.")
            org = None
            if args.org.lower() != "none":
                org = s.scalar(select(Organisation).where(Organisation.name == args.org))
                if org is None:
                    sys.exit(f"No organisation named {args.org!r}.")
                if u.role == "official" and org.kind != "government":
                    sys.exit("Officials must belong to a government organisation.")
            u.organisation_id = org.id if org else None
            audit.record(s, action="user_organisation_changed", purpose="privacy_admin", query=u.email,
                         outcome=f"-> {org.name if org else '(none)'} by cli:{getpass.getuser()}")
            s.commit()
            print(f"{u.email} -> {org.name if org else '(no organisation)'}")


if __name__ == "__main__":
    main()
