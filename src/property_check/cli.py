"""
Command line.

  property-check migrate                         apply database migrations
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
  property-check create-user --email E --name N --role R   (asks for the password)
  property-check serve [--host H] [--port P]     run the web app
"""
import argparse
import getpass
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
    sub.add_parser("migrate")
    p_ing = sub.add_parser("ingest")
    p_ing.add_argument("--dir")
    p_ing.add_argument("--force", action="store_true", help="re-read files even if unchanged")
    p_sync = sub.add_parser("sync")
    p_sync.add_argument("sources", nargs="*", help="default: every source")
    p_sync.add_argument("--force", action="store_true", help="ignore stored cursors and re-read everything")
    p_wrk = sub.add_parser("worker")
    p_wrk.add_argument("--once", action="store_true", help="drain due work, then exit")
    p_wrk.add_argument("--poll", type=float, default=5.0)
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
    p_user = sub.add_parser("create-user")
    p_user.add_argument("--email", required=True)
    p_user.add_argument("--name", required=True)
    p_user.add_argument("--role", required=True, choices=["citizen", "bank", "official", "admin"])
    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.add_argument("--with-worker", action="store_true",
                       help="also run the sync worker in a background thread (single-machine setups)")
    args = ap.parse_args(argv)

    from . import db
    from .config import get_settings

    if args.cmd == "migrate":
        migrate()
        print("Database is up to date.")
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
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        worker(poll_seconds=args.poll, once=args.once)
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
    elif args.cmd == "create-user":
        from .auth import check_password_policy, hash_password
        from .models import User
        email = args.email.strip().lower()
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
                       password_hash=hash_password(password)))
            s.commit()
        print(f"Created {args.role} {email}.")
    elif args.cmd == "serve":
        import uvicorn
        from .api import create_app
        if args.with_worker:
            import logging
            import threading
            from .sync import worker
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
            threading.Thread(target=worker, name="sync-worker", daemon=True).start()
        config = uvicorn.Config(create_app(), host=args.host, port=args.port, proxy_headers=True)
        import logging
        logging.getLogger("uvicorn.access").addFilter(StripQueryFilter())  # after uvicorn sets up logging
        uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
