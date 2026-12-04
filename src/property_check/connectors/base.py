"""
The connector contract.

A connector knows how to fetch one source's records and nothing else: it does not
touch the database, the matching engine or other sources. The sync engine
(property_check.sync) drives every connector the same way:

    connector.check()                     # configuration is usable, or ConfigError
    for page in connector.pages(cursor):  # retrieval + pagination (+ incremental via cursor)
        page.columns                      # field names, for schema-change detection
        for raw in page.records:
            row = connector.normalize(raw)  # canonical field names for this source
    connector.watermark                   # cursor to store after a successful sync
    connector.data_as_of                  # how fresh the source data is, if known

Errors say whether a retry can help (TransientError) or not (everything else).
"""
import os
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from .registry import SourceSpec


# ------------------------------------------------------------------ errors
class ConnectorError(Exception):
    """A sync failed in a way that retrying will not fix on its own."""
    retryable: ClassVar[bool] = False
    status: ClassVar[str] = "failed"


class TransientError(ConnectorError):
    """Timeouts, rate limits, 5xx responses: worth retrying later."""
    retryable = True


class AuthError(ConnectorError):
    """Credentials missing, rejected or expired. Needs a person to fix."""
    status = "auth_failed"


class ConfigError(ConnectorError):
    """The connector isn't configured well enough to run."""
    status = "not_configured"


class SchemaChangeError(ConnectorError):
    """The source's fields no longer match what we expect. Nothing is imported until a person reviews it."""
    status = "schema_changed"

    def __init__(self, message: str, *, fingerprint: str, missing: list[str], unexpected: list[str],
                 acceptable: bool):
        super().__init__(message)
        self.fingerprint, self.missing, self.unexpected, self.acceptable = fingerprint, missing, unexpected, acceptable


class CorruptImportError(ConnectorError):
    """Too many records failed validation; the whole batch is refused rather than half-imported."""


# ------------------------------------------------------------------ data shapes
@dataclass
class RawRecord:
    ref: str                          # the source's own identifier for the record
    data: dict                        # the record exactly as received (stored as evidence)
    updated_at: datetime | None = None
    row_number: int | None = None     # position in the source, for rejection reports


@dataclass
class Page:
    records: list[RawRecord]
    columns: frozenset[str]           # field names present in this page, after field mapping


# ------------------------------------------------------------------ configuration
@dataclass
class AuthConfig:
    """How to authenticate. Secrets are read from the environment at call time, never stored here."""
    type: str = "none"                # none | bearer | header
    secret_env: str | None = None     # e.g. PC_DORIS_API_TOKEN
    header: str = "Authorization"     # for type=header, e.g. X-Api-Key

    def secret(self) -> str | None:
        return os.environ.get(self.secret_env) if self.secret_env else None


@dataclass
class ConnectorConfig:
    source: str
    kind: str                         # csv | api | disabled
    enabled: bool = True
    settings: dict = field(default_factory=dict)   # non-secret settings only
    auth: AuthConfig = field(default_factory=AuthConfig)
    sync_interval_minutes: int = 0    # 0 = manual syncs only

    def public(self) -> dict:
        """Safe to show in the admin dashboard: no secrets, only whether one is set."""
        return {"kind": self.kind, "enabled": self.enabled, "settings": dict(self.settings),
                "auth": {"type": self.auth.type, "secret_env": self.auth.secret_env,
                         "secret_set": bool(self.auth.secret())},
                "sync_interval_minutes": self.sync_interval_minutes}


# ------------------------------------------------------------------ retries and redaction
@dataclass
class RetryPolicy:
    attempts: int = 4
    base_delay: float = 1.0
    max_delay: float = 30.0
    sleep: Callable[[float], None] = time.sleep

    def delay(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_delay)
        return min(self.base_delay * 2 ** (attempt - 1), self.max_delay) * (0.75 + random.random() / 2)


def with_retries(fn: Callable[[], object], policy: RetryPolicy):
    """Call fn, retrying TransientError with exponential backoff. Other errors propagate at once."""
    for attempt in range(1, policy.attempts + 1):
        try:
            return fn()
        except TransientError as e:
            if attempt == policy.attempts:
                raise
            policy.sleep(policy.delay(attempt, getattr(e, "retry_after", None)))


_URL_QUERY = re.compile(r"(https?://[^\s?#]+)\?[^\s]*")


def redact(text: str, secrets: list[str | None] = ()) -> str:
    """Strip query strings (they can carry tokens or search terms) and any known secret values."""
    out = _URL_QUERY.sub(r"\1?…", str(text))
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out[:500]


# ------------------------------------------------------------------ the interface
class Connector(ABC):
    kind: ClassVar[str]

    def __init__(self, spec: "SourceSpec", config: ConnectorConfig):
        self.spec, self.config = spec, config
        self.watermark: str | None = None
        self.data_as_of: datetime | None = None

    @property
    def source(self) -> str:
        return self.spec.source

    def check(self) -> None:
        """Raise ConfigError if the connector can't run as configured."""

    @abstractmethod
    def pages(self, cursor: str | None) -> Iterator[Page]:
        """Yield pages of records changed since `cursor` (None = everything). Set self.watermark."""

    def field_map(self) -> dict:
        return self.config.settings.get("field_map") or {}

    def map_columns(self, columns) -> frozenset[str]:
        fm = self.field_map()
        return frozenset(fm.get(c, c) for c in columns)

    def normalize(self, raw: RawRecord) -> dict:
        """Map a raw record to this source's canonical fields (the names the matching engine reads)."""
        fm = self.field_map()
        mapped = {fm.get(k, k): ("" if v is None else str(v).strip()) for k, v in raw.data.items()}
        return {col: mapped.get(col, "") for col in self.spec.schema.columns}

    def secrets(self) -> list[str | None]:
        return [self.config.auth.secret()]
