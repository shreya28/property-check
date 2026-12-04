"""
Create one local development account per role, with random passwords.

    .venv/bin/python tools/seed_dev_users.py

Passwords are written to .dev-accounts.txt (gitignored, readable only by you) and never
printed. Refuses to run unless PC_COOKIE_SECURE=false, as a guard against running it
against a deployed environment. Existing accounts are left alone.
"""
import os
import secrets
import sys
from pathlib import Path

from sqlalchemy import select

from property_check import db
from property_check.auth import hash_password
from property_check.config import get_settings
from property_check.models import User

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".dev-accounts.txt"
ROLES = {"citizen": "Demo Citizen", "bank": "Demo Bank Officer", "official": "Demo Revenue Official",
         "admin": "Demo Administrator"}


def main() -> None:
    os.chdir(ROOT)
    if get_settings().cookie_secure:
        sys.exit("Refusing: PC_COOKIE_SECURE is true, so this looks like a deployed environment.")
    lines = []
    with db.session() as s:
        for role, name in ROLES.items():
            email = f"{role}@demo.property-check.test"
            if s.scalar(select(User).where(User.email == email)):
                lines.append(f"{role:<9} {email}  (already existed; password unchanged)")
                continue
            password = secrets.token_urlsafe(18)
            s.add(User(email=email, display_name=name, role=role, password_hash=hash_password(password)))
            lines.append(f"{role:<9} {email}  {password}")
        s.commit()
    OUT.write_text("Local development accounts. Do not share or commit.\n\n" + "\n".join(lines) + "\n")
    OUT.chmod(0o600)
    print(f"Wrote {len(lines)} accounts to {OUT.name}")


if __name__ == "__main__":
    main()
