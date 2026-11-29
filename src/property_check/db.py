from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings

_engine: Engine | None = None
_factory: sessionmaker | None = None


def configure(url: str) -> None:
    """Point the app at a database. Called once at start-up (or by tests)."""
    global _engine, _factory
    _engine = create_engine(url, pool_pre_ping=True, future=True)
    _factory = sessionmaker(bind=_engine, expire_on_commit=False)


def engine() -> Engine:
    if _engine is None:
        configure(get_settings().database_url)
    return _engine


def session() -> Session:
    if _factory is None:
        configure(get_settings().database_url)
    return _factory()


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request, rolled back on error."""
    s = session()
    try:
        yield s
    finally:
        s.close()
