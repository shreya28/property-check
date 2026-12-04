"""
Logging, metrics and error tracking.

- Logs: one line per event, plain text (development) or JSON (staging/production, PC_LOG_FORMAT=json),
  each with the request id. Every line passes through logsafe's redaction filter.
- Request log: method, route *template* (e.g. /api/reports/{property_id}, never the actual id),
  status and duration. No query strings, request bodies, IP addresses or user ids: search terms,
  names and property identifiers never reach application logs. (Who searched what is in the
  audit log, which has its own access control and retention.)
- Metrics: Prometheus text format on /metrics (prometheus_client, Apache-2.0), protected by
  PC_METRICS_TOKEN. Labels are route templates, status codes and source names only.
- Error tracking: optional, Sentry protocol (works with self-hosted GlitchTip or Sentry, both
  open source). Only when PC_ERROR_TRACKING_DSN is set and sentry-sdk is installed. Requests,
  cookies, headers, user data and local variables are stripped before anything is sent.
"""
import contextvars
import json
import logging
import sys
import time
import uuid
from datetime import datetime, timezone

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily

from . import logsafe

log = logging.getLogger("property_check.ops")
request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")

REGISTRY = CollectorRegistry(auto_describe=True)
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
HTTP_REQUESTS = Counter("pc_http_requests_total", "HTTP requests", ["method", "route", "status"], registry=REGISTRY)
HTTP_LATENCY = Histogram("pc_http_request_duration_seconds", "HTTP request latency", ["method", "route"],
                         buckets=_BUCKETS, registry=REGISTRY)
HTTP_IN_FLIGHT = Gauge("pc_http_requests_in_flight", "HTTP requests being handled", registry=REGISTRY)
DB_QUERY_LATENCY = Histogram("pc_db_query_duration_seconds", "Database statement latency", ["operation"],
                             buckets=_BUCKETS, registry=REGISTRY)
DB_SLOW_QUERIES = Counter("pc_db_slow_queries_total", "Statements slower than PC_DB_SLOW_QUERY_MS",
                          registry=REGISTRY)
ERRORS = Counter("pc_errors_total", "Unhandled errors", ["where"], registry=REGISTRY)
JOBS = Counter("pc_worker_jobs_total", "Background sync jobs finished", ["source", "status"], registry=REGISTRY)
JOB_DURATION = Histogram("pc_worker_job_duration_seconds", "Background sync job duration", ["source"],
                         buckets=(0.1, 0.5, 1, 5, 15, 60, 300, 900), registry=REGISTRY)
ALERTS = Counter("pc_alerts_sent_total", "Alerts raised", ["key"], registry=REGISTRY)


# --------------------------------------------------------------------------------------- logging
class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


class JsonFormatter(logging.Formatter):
    def __init__(self, environment: str = "", release: str = ""):
        super().__init__()
        self.static = {"env": environment, "release": release}

    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname.lower(), "logger": record.name, "msg": record.getMessage(),
               **self.static}
        rid = getattr(record, "request_id", "")
        if rid:
            out["request_id"] = rid
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            out.update({k: v for k, v in fields.items() if k not in out})
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            out["exc"] = logsafe.redact(record.exc_text)
        return json.dumps(out, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict) and fields and record.name != "property_check.access":
            line += " " + " ".join(f"{k}={v}" for k, v in fields.items())
        return line


def configure_logging(settings) -> None:
    """Route every logger (ours and uvicorn's) to one stdout handler with redaction."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(settings.environment, settings.release) if settings.log_format == "json"
                         else TextFormatter())
    handler.addFilter(RequestIdFilter())
    handler.addFilter(logsafe.RedactFilter())
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    # Our request log replaces uvicorn's access log (it has no route templates and logs raw paths).
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = True
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)   # never log SQL parameters


def log_request(method: str, route: str, status: int, seconds: float) -> None:
    logging.getLogger("property_check.access").info(
        "%s %s %s %.1fms", method, route, status, seconds * 1000,
        extra={"fields": {"event": "request", "method": method, "route": route, "status": status,
                          "duration_ms": round(seconds * 1000, 1)}})


def new_request_id(incoming: str | None) -> str:
    # Accept a proxy's id only if it looks like an id (no free text into the logs).
    if incoming and len(incoming) <= 64 and all(c.isalnum() or c in "-_." for c in incoming):
        return incoming
    return uuid.uuid4().hex


def route_template(request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if path else "unmatched"


# ------------------------------------------------------------------------------- database metrics
def instrument_engine(engine, slow_ms: int) -> None:
    from sqlalchemy import event

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("pc_t0", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):
        stack = conn.info.get("pc_t0")
        if not stack:
            return
        elapsed = time.perf_counter() - stack.pop()
        op = (statement.lstrip().split(None, 1) or ["other"])[0].lower()
        op = op if op in ("select", "insert", "update", "delete", "with") else "other"
        DB_QUERY_LATENCY.labels(op).observe(elapsed)
        if elapsed * 1000 >= slow_ms:
            DB_SLOW_QUERIES.inc()
            # The statement's shape only: bound parameters (values) are never included.
            shape = " ".join(statement.split())[:300]
            log.warning("slow query %.0fms: %s", elapsed * 1000, shape,
                        extra={"fields": {"event": "slow_query", "duration_ms": round(elapsed * 1000)}})


class StateCollector:
    """Read at scrape time: pool use, worker heartbeats, connector sync state, last backup."""

    def collect(self):
        from . import db
        up = GaugeMetricFamily("pc_database_up", "1 if the database answered the metrics query")
        pool = GaugeMetricFamily("pc_db_pool_connections", "Connections in this process's pool", labels=["state"])
        try:
            p = db.engine().pool
            if hasattr(p, "checkedout"):
                pool.add_metric(["checked_out"], p.checkedout())
                pool.add_metric(["idle"], p.checkedin())
                pool.add_metric(["overflow"], max(p.overflow(), 0))
        except Exception:
            pass
        yield pool
        try:
            from .ops import snapshot
            snap = snapshot()
            up.add_metric([], 1)
        except Exception:
            up.add_metric([], 0)
            yield up
            return
        yield up
        hb = GaugeMetricFamily("pc_worker_heartbeat_age_seconds", "Seconds since a worker last checked in",
                               labels=["worker"])
        for w in snap["workers"]:
            hb.add_metric([w["name"]], w["age_seconds"])
        yield hb
        fails = GaugeMetricFamily("pc_source_consecutive_failures", "Failed syncs in a row", labels=["source"])
        since = GaugeMetricFamily("pc_source_seconds_since_success", "Seconds since the last good sync",
                                  labels=["source"])
        queued = GaugeMetricFamily("pc_sync_jobs_queued", "Sync jobs waiting or running", labels=["status"])
        for s in snap["sources"]:
            fails.add_metric([s["source"]], s["consecutive_failures"])
            if s["seconds_since_success"] is not None:
                since.add_metric([s["source"]], s["seconds_since_success"])
        for status, n in snap["jobs"].items():
            queued.add_metric([status], n)
        yield fails
        yield since
        yield queued
        try:
            from .ops import db_stats
            d = db_stats(top=0)
            conns = GaugeMetricFamily("pc_db_connections", "Server connections to this database", labels=["state"])
            for state, n in d["connections"].items():
                conns.add_metric([state], n)
            yield conns
            yield GaugeMetricFamily("pc_db_max_connections", "Server max_connections", value=d["max_connections"])
            yield GaugeMetricFamily("pc_db_size_bytes", "Database size", value=d["size_bytes"])
            if d["cache_hit_pct"] is not None:
                yield GaugeMetricFamily("pc_db_cache_hit_ratio", "Buffer cache hit ratio", value=d["cache_hit_pct"] / 100)
            yield GaugeMetricFamily("pc_db_deadlocks", "Deadlocks since stats reset", value=d["deadlocks"])
            yield GaugeMetricFamily("pc_db_longest_transaction_seconds", "Oldest open transaction",
                                    value=d["longest_transaction_s"])
        except Exception:
            pass
        backup = GaugeMetricFamily("pc_backup_age_seconds", "Seconds since the newest backup in PC_BACKUP_DIR")
        if snap["backup_age_seconds"] is not None:
            backup.add_metric([], snap["backup_age_seconds"])
        yield backup

    def describe(self):
        return []


REGISTRY.register(StateCollector())


def info_metric(settings) -> None:
    g = Gauge("pc_build_info", "Release and environment", ["release", "environment"], registry=REGISTRY)
    g.labels(settings.release, settings.environment).set(1)


_info_done = False


def ensure_info(settings) -> None:
    global _info_done
    if not _info_done:
        info_metric(settings)
        _info_done = True


# ---------------------------------------------------------------------------------- error tracking
def scrub_event(event: dict, hint=None) -> dict | None:
    """Remove anything personal from an error report before it leaves the server."""
    for key in ("request", "user", "breadcrumbs", "extra", "contexts", "server_name"):
        event.pop(key, None)
    for exc in (event.get("exception") or {}).get("values", []) or []:
        if exc.get("value"):
            exc["value"] = logsafe.redact(str(exc["value"]))[:500]
        for frame in (exc.get("stacktrace") or {}).get("frames", []) or []:
            frame.pop("vars", None)
    if event.get("message"):
        event["message"] = logsafe.redact(str(event["message"]))[:500]
    if isinstance(event.get("logentry"), dict):
        event["logentry"].pop("params", None)
        if event["logentry"].get("message"):
            event["logentry"]["message"] = logsafe.redact(str(event["logentry"]["message"]))[:500]
    return event


def init_error_tracking(settings) -> bool:
    from . import secretstore
    dsn = secretstore.get("PC_ERROR_TRACKING_DSN")
    if not dsn:
        return False
    try:
        import sentry_sdk
    except ImportError:
        log.warning("PC_ERROR_TRACKING_DSN is set but sentry-sdk isn't installed (pip install "
                    "'property-check[observability]'); errors are only logged")
        return False
    sentry_sdk.init(dsn=dsn, environment=settings.environment, release=settings.release,
                    send_default_pii=False, include_local_variables=False, max_breadcrumbs=0,
                    traces_sample_rate=0.0, before_send=scrub_event, default_integrations=True)
    return True
