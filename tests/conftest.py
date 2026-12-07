"""
Tests run against a real PostgreSQL database, created fresh for each test session.
Set PC_TEST_DATABASE_URL to point elsewhere; its database name must contain "test",
because the suite drops and recreates it.
"""
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "demo"
TEST_URL = os.environ.get("PC_TEST_DATABASE_URL", "postgresql+psycopg://localhost/property_check_test")
PASSWORD = "correct horse battery staple"

os.environ["PC_DATABASE_URL"] = TEST_URL
os.environ["PC_ENVIRONMENT"] = "testing"
os.environ["PC_BACKUP_DIR"] = str(ROOT / "backups-test")
for _k in ("PC_BACKUP_KEY", "PC_METRICS_TOKEN", "PC_ALERT_WEBHOOK_URL", "PC_ERROR_TRACKING_DSN",
           "PC_MIGRATION_DATABASE_URL", "PC_PRODUCTION_APPROVAL_REF"):
    os.environ.pop(_k, None)
os.environ["PC_COOKIE_SECURE"] = "false"   # TestClient talks plain http
os.environ["PC_DATA_DIR"] = str(DATA)
os.environ["PC_SECRETS_NO_DOTENV"] = "1"   # never pick up a developer's .env secrets
os.environ.pop("PC_ARCHIVE_KEY", None)
os.environ.pop("PC_SECRETS_DIR", None)
os.environ["PC_SSO_CONFIG"] = str(ROOT / "tests" / "no-sso.toml")
# Two-factor secrets are encrypted with a throwaway key generated per test run.
from cryptography.fernet import Fernet  # noqa: E402
os.environ["PC_MFA_ENCRYPTION_KEYS"] = Fernet.generate_key().decode()
# Every test request comes from the same address ("testclient"), so per-IP limits are raised for the
# suite. Per-account and per-user limits keep their real defaults; test_security_api tests IP limits.
for _k in ("PC_RL_API_PER_IP_MINUTE", "PC_RL_LOGIN_PER_IP_15MIN", "PC_RL_SEARCH_PER_IP_MINUTE"):
    os.environ[_k] = "1000000"

from property_check import db  # noqa: E402
from property_check.api import create_app  # noqa: E402
from property_check.auth import hash_password  # noqa: E402
from property_check.cli import migrate  # noqa: E402
from property_check.config import get_settings  # noqa: E402
from property_check import mfa  # noqa: E402
from property_check.models import Organisation, ReviewDecision, User, UserMFA  # noqa: E402
from property_check.pipeline import ingest, recompute  # noqa: E402


@pytest.fixture(scope="session")
def database():
    url = make_url(TEST_URL)
    assert url.database and "test" in url.database, "Refusing to wipe a database whose name lacks 'test'."
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()
    get_settings.cache_clear()
    db.configure(TEST_URL)
    migrate(TEST_URL)
    with db.session() as s:
        ingest(s, DATA)
    yield TEST_URL


@pytest.fixture
def session(database):
    with db.session() as s:
        yield s


TEST_ORGS = {"bank": ("Test Bank (synthetic)", "bank"),
             "official": ("Test Revenue Department (synthetic)", "government")}


def org_id(name: str, kind: str) -> int:
    with db.session() as s:
        org = s.scalar(select(Organisation).where(Organisation.name == name))
        if org is None:
            org = Organisation(name=name, kind=kind)
            s.add(org)
            s.commit()
        return org.id


MFA_SECRETS: dict[str, str] = {}    # email -> TOTP secret, for users enrolled by make_user


def enrol_mfa(email: str) -> str:
    """Turn two-factor on for a user directly in the database (as if they had set it up)."""
    secret = mfa.new_secret()
    with db.session() as s:
        u = s.scalar(select(User).where(User.email == email))
        s.merge(UserMFA(user_id=u.id, secret_enc=mfa._enc(secret), enabled_at=mfa._now(), last_step=0))
        s.commit()
    MFA_SECRETS[email] = secret
    return secret


def fresh_code(email: str) -> str:
    """A valid code for the user. Resets the replay guard first, since tests sign in many times a minute."""
    with db.session() as s:
        u = s.scalar(select(User).where(User.email == email))
        s.execute(text("UPDATE user_mfa SET last_step = 0 WHERE user_id = :u"), {"u": u.id})
        s.commit()
    return mfa.totp(MFA_SECRETS[email], mfa.current_step())


@pytest.fixture
def make_user(database):
    """Bank and official users belong to a test organisation unless `org` says otherwise (None = none).
    Officials and administrators (the roles that must use two-factor) get it set up unless mfa=False."""
    def _make(role: str, password: str = PASSWORD, org: tuple | None | bool = True, mfa: bool | None = None) -> str:
        email = f"{role}-{uuid.uuid4().hex[:8]}@example.test"
        if org is True:
            org = TEST_ORGS.get(role)
        with db.session() as s:
            s.add(User(email=email, display_name=f"Test {role}", role=role, password_hash=hash_password(password),
                       organisation_id=org_id(*org) if org else None))
            s.commit()
        if mfa is True or (mfa is None and role in get_settings().mfa_roles):
            enrol_mfa(email)
        return email
    return _make


@pytest.fixture
def client(database):
    with TestClient(create_app()) as c:
        yield c


def login(client: TestClient, email: str, password: str = PASSWORD, acknowledge: bool = True) -> str:
    """Sign in, acknowledge the current privacy notice (unless told not to) and return the CSRF token."""
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    if r.json().get("mfa_required"):
        r = client.post("/api/auth/mfa", json={"code": fresh_code(email)})
        assert r.status_code == 200, r.text
    csrf = r.json()["csrf"]
    if acknowledge:
        version = client.get("/api/privacy/notice").json()["version"]
        r = client.post("/api/privacy/notice/acknowledge", json={"version": version}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 200, r.text
    return csrf


@pytest.fixture
def signed_in(client, make_user):
    def _as(role: str) -> tuple[TestClient, str]:
        client.cookies.clear()
        return client, login(client, make_user(role))
    return _as


@pytest.fixture
def clean_decisions(database):
    """Undo any review decisions a test makes, so tests don't affect each other."""
    yield
    with db.session() as s:
        s.execute(delete(ReviewDecision))
        recompute(s)
        s.commit()
