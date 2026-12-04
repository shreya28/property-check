"""
Command line.

  property-check migrate                     apply database migrations
  property-check ingest [--dir DIR]          load source files and rebuild everything
  property-check create-user --email E --name N --role R   (asks for the password)
  property-check serve [--host H] [--port P] run the web app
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


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="property-check")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    p_ing = sub.add_parser("ingest")
    p_ing.add_argument("--dir")
    p_user = sub.add_parser("create-user")
    p_user.add_argument("--email", required=True)
    p_user.add_argument("--name", required=True)
    p_user.add_argument("--role", required=True, choices=["citizen", "bank", "official", "admin"])
    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)
    args = ap.parse_args(argv)

    from . import db
    from .config import get_settings

    if args.cmd == "migrate":
        migrate()
        print("Database is up to date.")
    elif args.cmd == "ingest":
        from .pipeline import ingest
        with db.session() as s:
            stats = ingest(s, args.dir or get_settings().data_dir)
        print(f"Ingested: {stats}")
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
        uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True)


if __name__ == "__main__":
    main()
