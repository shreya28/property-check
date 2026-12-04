"""
Rate limiting, shared by every app process and worker through PostgreSQL.

Fixed windows: a counter per (key, window start) in the UNLOGGED table rate_counters, bumped with
one INSERT ... ON CONFLICT ... RETURNING. Each bump runs in its own short transaction, so a request
that later fails or rolls back still counts (an attacker can't dodge the limit by causing errors).

Keys look like "login:ip:203.0.113.9" or "search:user:<uuid>". They hold IP addresses, so rows
are deleted soon after their window ends (sweep()).

Limits are settings (config.py, PC_RL_*). Exceeding one returns 429 with Retry-After, and the
first refusal in each window is recorded as a `rate_limited` security event.
"""
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request
from sqlalchemy import text

from . import db as dbm
from .config import get_settings

_BUMP = text("""
    INSERT INTO rate_counters (key, window_start, count) VALUES (:k, :w, 1)
    ON CONFLICT (key, window_start) DO UPDATE SET count = rate_counters.count + 1
    RETURNING count
""")


@dataclass
class Hit:
    count: int
    limit: int
    retry_after: int

    @property
    def allowed(self) -> bool:
        return self.count <= self.limit

    @property
    def first_refusal(self) -> bool:
        return self.count == self.limit + 1


def _window(seconds: int, now: datetime) -> tuple[datetime, int]:
    epoch = int(now.timestamp())
    start = epoch - epoch % seconds
    return datetime.fromtimestamp(start, timezone.utc), start + seconds - epoch


def bump(key: str, limit: int, seconds: int) -> Hit:
    now = datetime.now(timezone.utc)
    start, retry = _window(seconds, now)
    with dbm.engine().begin() as c:
        count = c.execute(_BUMP, {"k": key[:200], "w": start}).scalar_one()
        if random.random() < 0.01:
            sweep(c, now)
    return Hit(count, limit, max(retry, 1))


def peek(key: str, seconds: int) -> int:
    start, _ = _window(seconds, datetime.now(timezone.utc))
    with dbm.engine().connect() as c:
        return c.execute(text("SELECT count FROM rate_counters WHERE key = :k AND window_start = :w"),
                         {"k": key[:200], "w": start}).scalar() or 0


def sweep(conn, now: datetime | None = None) -> int:
    """Delete counters whose window ended more than a day ago (the longest window is a day)."""
    now = now or datetime.now(timezone.utc)
    return conn.execute(text("DELETE FROM rate_counters WHERE window_start < :t"),
                        {"t": now - timedelta(days=2)}).rowcount


def first_in_window(key: str, seconds: int) -> bool:
    """True once per window for a key: used to record an alert once instead of on every request."""
    return bump("once:" + key, 1, seconds).count == 1


def enforce(request: Request, rules: list[tuple[str, int, int]], user=None) -> None:
    """Apply limits: rules are (key, limit, window seconds). Raises 429 on the first exceeded rule."""
    if not get_settings().rate_limit_enabled:
        return
    for key, limit, seconds in rules:
        if limit <= 0:
            continue
        hit = bump(key, limit, seconds)
        if not hit.allowed:
            if hit.first_refusal:
                from . import security
                security.event_now("rate_limited", user=user, request=request, severity="warning",
                                   query=key.split(":")[0], outcome=f"more than {limit} in {seconds}s",
                                   details={"rule": key.rsplit(":", 1)[0] if ":" in key else key,
                                            "limit": limit, "window_seconds": seconds})
            raise HTTPException(429, "Too many requests. Wait a moment and try again.",
                                headers={"Retry-After": str(hit.retry_after)})
