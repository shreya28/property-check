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
from property_check.models import Organisation, User

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".dev-accounts.txt"
ROLES = {"citizen": "Demo Citizen", "bank": "Demo Bank Officer", "official": "Demo Revenue Official",
         "admin": "Demo Administrator"}
# Synthetic organisations; bank and official users must belong to one to search.
ORGS = {"bank": ("Demo Bank (synthetic)", "bank"), "official": ("Demo Revenue Department (synthetic)", "government")}


def org_for(s, role):
    if role not in ORGS:
        return None
    name, kind = ORGS[role]
    org = s.scalar(select(Organisation).where(Organisation.name == name))
    if org is None:
        org = Organisation(name=name, kind=kind)
        s.add(org)
        s.flush()
    return org.id


def main() -> None:
    os.chdir(ROOT)
    if get_settings().cookie_secure:
        sys.exit("Refusing: PC_COOKIE_SECURE is true, so this looks like a deployed environment.")
    lines = []
    with db.session() as s:
        for role, name in ROLES.items():
            email = f"{role}@demo.property-check.test"
            existing = s.scalar(select(User).where(User.email == email))
            if existing:
                if existing.organisation_id is None and role in ORGS:
                    existing.organisation_id = org_for(s, role)
                    lines.append(f"{role:<9} {email}  (already existed; linked to {ORGS[role][0]})")
                else:
                    lines.append(f"{role:<9} {email}  (already existed; password unchanged)")
                continue
            password = secrets.token_urlsafe(18)
            s.add(User(email=email, display_name=name, role=role, password_hash=hash_password(password),
                       organisation_id=org_for(s, role)))
            lines.append(f"{role:<9} {email}  {password}")
        s.commit()
    created = [line for line in lines if "(already existed" not in line]
    for line in lines:
        if "(already existed" in line:
            print(line)   # no secrets on these lines
    if created:   # append, so passwords of earlier accounts are never lost
        new_file = not OUT.exists()
        with open(OUT, "a") as f:
            if new_file:
                f.write("Local development accounts. Do not share or commit.\n\n")
            f.write("\n".join(created) + "\n")
        OUT.chmod(0o600)
        print(f"Added {len(created)} accounts to {OUT.name}")


if __name__ == "__main__":
    main()
