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
from sqlalchemy import create_engine, delete, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "demo"
TEST_URL = os.environ.get("PC_TEST_DATABASE_URL", "postgresql+psycopg://localhost/property_check_test")
PASSWORD = "correct horse battery staple"

os.environ["PC_DATABASE_URL"] = TEST_URL
os.environ["PC_COOKIE_SECURE"] = "false"   # TestClient talks plain http
os.environ["PC_DATA_DIR"] = str(DATA)

from property_check import db  # noqa: E402
from property_check.api import create_app  # noqa: E402
from property_check.auth import hash_password  # noqa: E402
from property_check.cli import migrate  # noqa: E402
from property_check.config import get_settings  # noqa: E402
from property_check.models import ReviewDecision, User  # noqa: E402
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


@pytest.fixture
def make_user(database):
    def _make(role: str, password: str = PASSWORD) -> str:
        email = f"{role}-{uuid.uuid4().hex[:8]}@example.test"
        with db.session() as s:
            s.add(User(email=email, display_name=f"Test {role}", role=role, password_hash=hash_password(password)))
            s.commit()
        return email
    return _make


@pytest.fixture
def client(database):
    with TestClient(create_app()) as c:
        yield c


def login(client: TestClient, email: str, password: str = PASSWORD) -> str:
    """Sign in and return the CSRF token."""
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf"]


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
