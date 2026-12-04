"""
HTTP JSON connector: a configurable adapter for an API we are given access to.

No official API for DORIS, DLRC, CERSAI or MCA21 is assumed. This adapter speaks the
*Property Check source feed contract v1*, described in docs/CONNECTORS.md:

    GET {base_url}{records_path}?limit=N[&updated_since=W][&page_token=T]
    200 -> {"records": [{"id": "...", "updated_at": "ISO-8601", "fields": {...}}],
            "next_page_token": "..." | null}

When a real source API is granted and differs, either a thin gateway translates it into
this contract, or a source-specific subclass overrides `fetch_page()` / `parse()`.

Security: HTTPS is required (an http:// URL is refused unless `allow_insecure` is set
for local testing). Tokens come from an environment variable named in the config, are
sent only in headers, and are redacted from every error message.
"""
from collections.abc import Iterator
from datetime import datetime, timezone

import httpx

from .base import (AuthError, ConfigError, Connector, ConnectorError, CostNotApprovedError, Meter, Page,
                   RawRecord, RetryPolicy, TransientError, redact, with_retries)


class _RetryableHTTP(TransientError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class HttpJsonConnector(Connector):
    kind = "api"

    def __init__(self, spec, config, *, transport: httpx.BaseTransport | None = None,
                 retry: RetryPolicy | None = None, meter: Meter | None = None):
        super().__init__(spec, config)
        self._transport = transport
        self.retry = retry or RetryPolicy()
        self.meter = meter or Meter()   # the sync engine swaps in a quota/usage meter

    # ---------------------------------------------------------- configuration
    @property
    def base_url(self) -> str:
        return (self.config.settings.get("base_url") or "").rstrip("/")

    def check(self) -> None:
        s = self.config.settings
        if self.config.kind != "api":
            raise ConfigError(f"{self.source}: not in API mode; no API calls are made.")
        if not self.config.authorization_ref.strip():
            raise ConfigError(f"{self.source}: API mode needs an authorization_ref recording the agreement or "
                              "written permission that grants access. An adapter existing doesn't mean an "
                              "official API does.")
        if not self.base_url:
            raise ConfigError(f"{self.source}: API base URL is not configured. "
                              "This source stays disabled until official access is granted.")
        if not self.base_url.startswith("https://") and not s.get("allow_insecure"):
            raise ConfigError(f"{self.source}: the API URL must use https://.")
        auth = self.config.auth
        if auth.type not in ("none", "bearer", "header"):
            raise ConfigError(f"{self.source}: unknown auth type '{auth.type}'.")
        if auth.type != "none" and not auth.secret():
            raise ConfigError(f"{self.source}: credential variable {auth.secret_env} is not set.")
        limits = self.config.limits
        problem = limits.paid_usage_problem() if limits else None
        if problem:
            raise CostNotApprovedError(f"{self.source}: {problem}. No call was made.")

    def _headers(self) -> dict:
        h = {"Accept": "application/json", "User-Agent": "PropertyCheck-connector/1"}
        auth = self.config.auth
        if auth.type == "bearer":
            h["Authorization"] = f"Bearer {auth.secret()}"
        elif auth.type == "header":
            h[auth.header] = auth.secret()
        return h

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, headers=self._headers(), transport=self._transport,
                            timeout=float(self.config.settings.get("timeout_seconds", 20)),
                            follow_redirects=False)

    # ---------------------------------------------------------- retrieval
    def fetch_page(self, client: httpx.Client, params: dict) -> dict:
        path = self.config.settings.get("records_path", "/records")

        def call():
            self.meter.before_call()          # rate limit, quota and budget: may refuse before calling
            try:
                r = client.get(path, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                self.meter.after_call(False, 0)
                raise _RetryableHTTP(f"{self.source}: network error ({type(e).__name__}).") from None
            n = 0
            if r.status_code == 200:
                try:
                    n = len(r.json().get("records") or [])
                except (ValueError, AttributeError):
                    n = 0
            self.meter.after_call(r.status_code == 200, n)
            if r.status_code in (401, 403):
                raise AuthError(f"{self.source}: the API refused our credentials (HTTP {r.status_code}).")
            if r.status_code == 429 or r.status_code >= 500:
                ra = r.headers.get("Retry-After")
                raise _RetryableHTTP(f"{self.source}: API returned HTTP {r.status_code}.",
                                     float(ra) if ra and ra.isdigit() else None)
            if r.status_code != 200:
                raise ConnectorError(f"{self.source}: API returned HTTP {r.status_code}.")
            try:
                body = r.json()
            except ValueError:
                raise ConnectorError(f"{self.source}: API response is not valid JSON.") from None
            if not isinstance(body, dict) or not isinstance(body.get("records"), list):
                raise ConnectorError(f"{self.source}: API response doesn't follow the feed contract.")
            return body

        try:
            return with_retries(call, self.retry)
        except ConnectorError as e:
            raise type(e)(redact(str(e), self.secrets())) from None

    def parse(self, item: dict, n: int) -> RawRecord:
        if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
            return RawRecord(ref="", data={}, row_number=n)
        updated = None
        if item.get("updated_at"):
            try:
                updated = datetime.fromisoformat(str(item["updated_at"]).replace("Z", "+00:00"))
            except ValueError:
                updated = None
        return RawRecord(ref=str(item.get("id") or "").strip(), data=item["fields"], updated_at=updated,
                         row_number=n)

    def pages(self, cursor: str | None) -> Iterator[Page]:
        self.check()
        limit = int(self.config.settings.get("page_size", 200))
        max_pages = int(self.config.settings.get("max_pages", 10_000))
        newest: datetime | None = None
        token, n = None, 0
        with self._client() as client:
            for _ in range(max_pages):
                params = {"limit": limit}
                if cursor:
                    params["updated_since"] = cursor
                if token:
                    params["page_token"] = token
                body = self.fetch_page(client, params)
                records = []
                for item in body["records"]:
                    n += 1
                    rec = self.parse(item, n)
                    records.append(rec)
                    if rec.updated_at and (newest is None or rec.updated_at > newest):
                        newest = rec.updated_at
                columns = self.map_columns({k for r in records for k in r.data})
                if records:
                    yield Page(records, columns)
                token = body.get("next_page_token")
                if not token:
                    break
            else:
                raise ConnectorError(f"{self.source}: stopped after {max_pages} pages; check the API's paging.")
        # Only advance the cursor past what we actually saw.
        self.watermark = newest.astimezone(timezone.utc).isoformat() if newest else cursor
        self.data_as_of = newest
