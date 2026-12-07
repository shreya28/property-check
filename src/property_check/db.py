"""
Database connections.

One SQLAlchemy engine per process with a bounded pool (PC_DB_POOL_SIZE + PC_DB_MAX_OVERFLOW), a wait
limit (PC_DB_POOL_TIMEOUT_S), pre-ping and recycling, so dropped or failed-over connections are replaced.
Every connection gets a statement timeout, a lock timeout and an idle-in-transaction timeout, so a
slow query or a stuck transaction can't hold connections or locks indefinitely.

Behind PgBouncer in transaction mode (PC_DB_EXTERNAL_POOLER=true) the app keeps no pool of its own,
disables server-side prepared statements, and expects the timeouts to be set on the database role
(ALTER ROLE ... SET statement_timeout), because per-connection SET doesn't survive transaction pooling.

Sizing: total connections = (app processes + worker processes) x (pool size + overflow); keep it well
under the server's max_connections (docs/DEPLOYMENT.md).
"""
from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from .config import get_settings

_engine: Engine | None = None
_factory: sessionmaker | None = None


def make_engine(url: str, *, application_name: str = "property-check") -> Engine:
    s = get_settings()
    connect_args = {"connect_timeout": s.db_connect_timeout_s, "application_name": application_name[:63]}
    if s.db_external_pooler:
        connect_args["prepare_threshold"] = None
        engine = create_engine(url, poolclass=NullPool, connect_args=connect_args)
    else:
        engine = create_engine(url, pool_size=s.db_pool_size, max_overflow=s.db_max_overflow,
                               pool_timeout=s.db_pool_timeout_s, pool_recycle=s.db_pool_recycle_s,
                               pool_pre_ping=True, pool_use_lifo=True, connect_args=connect_args)

        @event.listens_for(engine, "connect")
        def _timeouts(dbapi_conn, _record):
            with dbapi_conn.cursor() as cur:
                cur.execute(f"SET statement_timeout = {int(s.db_statement_timeout_ms)}; "
                            f"SET lock_timeout = {int(s.db_lock_timeout_ms)}; "
                            "SET idle_in_transaction_session_timeout = 60000")
            dbapi_conn.commit()
    from .observability import instrument_engine
    instrument_engine(engine, s.db_slow_query_ms)
    return engine


def configure(url: str) -> None:
    """Point the app at a database. Called once at start-up (or by tests)."""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = make_engine(url)
    _factory = sessionmaker(bind=_engine, expire_on_commit=False)


def engine() -> Engine:
    if _engine is None:
        configure(get_settings().database_url)
    return _engine


def session() -> Session:
    if _factory is None:
        configure(get_settings().database_url)
    return _factory()


def dispose() -> None:
    """Close pooled connections (at shutdown, and in a forked child before it uses the database)."""
    if _engine is not None:
        _engine.dispose()


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request, rolled back on error."""
    s = session()
    try:
        yield s
    finally:
        s.close()
