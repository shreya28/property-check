"""
Central integration configuration: config/integrations.toml, overridden by environment variables.

Precedence: environment variable > integrations.toml > built-in default.

Secrets never live in the TOML file. The loader refuses keys or values that look like credentials;
each source names the environment variable that holds its credential (token_env).
"""
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DEFAULT_FILE = "config/integrations.toml"
MODES = ("csv", "api", "disabled")
_SECRET_KEY = re.compile(r"(password|secret|token|api_key|apikey|private_key)$", re.I)
_SECRET_VALUE = re.compile(r"^(Bearer\s|ghp_|gho_|sk-|eyJ)", re.I)


class IntegrationConfigError(ValueError):
    pass


@dataclass(frozen=True)
class UsageLimits:
    requests_per_minute: int = 30
    monthly_call_limit: int = 10000          # 0 = no API calls allowed
    monthly_record_limit: int = 0            # 0 = no record cap
    cost_per_call_inr: float = 0.0
    cost_per_record_inr: float = 0.0
    monthly_budget_inr: float = 0.0
    paid_usage_approved: bool = False
    approved_by: str = ""
    approved_on: str = ""
    alert_at_percent: int = 80

    @property
    def is_paid(self) -> bool:
        return self.cost_per_call_inr > 0 or self.cost_per_record_inr > 0

    def paid_usage_problem(self) -> str | None:
        """Why paid usage may not proceed, or None if it may (or the source is free)."""
        if not self.is_paid:
            return None
        if not self.paid_usage_approved or not self.approved_by or not self.approved_on:
            return ("this source charges per use, and paid usage is not approved "
                    "(set paid_usage_approved, approved_by and approved_on)")
        if self.monthly_budget_inr <= 0:
            return "this source charges per use but has no monthly_budget_inr"
        return None


@dataclass(frozen=True)
class SourceIntegration:
    source: str
    mode: str = "csv"
    csv_path: str = ""
    authorization_ref: str = ""
    base_url: str = ""
    records_path: str = "/records"
    auth: str = "bearer"
    token_env: str = ""
    key_header: str = "X-Api-Key"
    field_map: dict = field(default_factory=dict)
    page_size: int = 200
    sync_interval_minutes: int = 0
    limits: UsageLimits = field(default_factory=UsageLimits)


def _num(v, kind, name):
    try:
        x = kind(v)
    except (TypeError, ValueError):
        raise IntegrationConfigError(f"{name} must be a number.") from None
    if x < 0:
        raise IntegrationConfigError(f"{name} can't be negative.")
    return x


def _bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _check_no_secrets(data, path="") -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            if _SECRET_KEY.search(str(k)) and not str(k).endswith("_env"):
                raise IntegrationConfigError(
                    f"'{path}{k}' looks like a credential. Put secrets in environment variables, "
                    "and name the variable with a *_env key instead.")
            _check_no_secrets(v, f"{path}{k}.")
    elif isinstance(data, str) and _SECRET_VALUE.search(data):
        raise IntegrationConfigError(f"'{path.rstrip('.')}' looks like it contains a credential.")


@lru_cache(maxsize=8)
def _read_file(path: str, mtime: float) -> dict:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    _check_no_secrets(data)
    return data


def load_file(path: str | Path | None = None) -> dict:
    p = Path(path or os.environ.get("PC_INTEGRATIONS_FILE") or DEFAULT_FILE)
    if not p.is_absolute() and not p.exists():
        p = Path(__file__).resolve().parents[2] / p   # source checkout
    if not p.exists():
        return {}
    return _read_file(str(p), p.stat().st_mtime)


def source_integration(source: str, env: Mapping[str, str] | None = None,
                       file_data: dict | None = None) -> SourceIntegration:
    env = os.environ if env is None else env
    data = load_file() if file_data is None else file_data
    base = dict((data.get("sources") or {}).get(source) or {})
    defaults = data.get("defaults") or {}
    p = f"PC_{source}_"

    def pick(key, env_key=None, default=None):
        ek = p + (env_key or key.upper())
        return env[ek] if ek in env and env[ek] != "" else base.get(key, default)

    mode = str(pick("mode", "CONNECTOR", "csv")).strip().lower()
    if mode not in MODES:
        raise IntegrationConfigError(f"{source}: mode must be one of {', '.join(MODES)}.")
    fm = pick("field_map", "API_FIELD_MAP", {}) or {}
    if isinstance(fm, str):
        import json
        try:
            fm = json.loads(fm)
        except json.JSONDecodeError:
            raise IntegrationConfigError(f"{source}: {p}API_FIELD_MAP is not valid JSON.") from None
    limits = UsageLimits(
        requests_per_minute=_num(pick("requests_per_minute", "API_REQUESTS_PER_MINUTE", 30), int, "requests_per_minute"),
        monthly_call_limit=_num(pick("monthly_call_limit", "API_MONTHLY_CALL_LIMIT", 10000), int, "monthly_call_limit"),
        monthly_record_limit=_num(pick("monthly_record_limit", "API_MONTHLY_RECORD_LIMIT", 0), int,
                                  "monthly_record_limit"),
        cost_per_call_inr=_num(pick("cost_per_call_inr", "API_COST_PER_CALL_INR", 0), float, "cost_per_call_inr"),
        cost_per_record_inr=_num(pick("cost_per_record_inr", "API_COST_PER_RECORD_INR", 0), float,
                                 "cost_per_record_inr"),
        monthly_budget_inr=_num(pick("monthly_budget_inr", "API_MONTHLY_BUDGET_INR", 0), float, "monthly_budget_inr"),
        paid_usage_approved=_bool(pick("paid_usage_approved", "API_PAID_USAGE_APPROVED", False)),
        approved_by=str(pick("approved_by", "API_APPROVED_BY", "") or ""),
        approved_on=str(pick("approved_on", "API_APPROVED_ON", "") or ""),
        alert_at_percent=_num(defaults.get("alert_at_percent", 80), int, "alert_at_percent"),
    )
    return SourceIntegration(
        source=source, mode=mode,
        csv_path=str(pick("csv_path", "CSV_PATH", "") or ""),
        authorization_ref=str(pick("authorization_ref", "API_AUTHORIZATION_REF", "") or ""),
        base_url=str(pick("base_url", "API_BASE_URL", "") or ""),
        records_path=str(pick("records_path", "API_RECORDS_PATH", "/records") or "/records"),
        auth=str(pick("auth", "API_AUTH", "bearer") or "bearer"),
        token_env=str(pick("token_env", "API_TOKEN_ENV", p + "API_TOKEN") or p + "API_TOKEN"),
        key_header=str(pick("key_header", "API_KEY_HEADER", "X-Api-Key") or "X-Api-Key"),
        field_map=fm, page_size=_num(pick("page_size", "API_PAGE_SIZE", 200), int, "page_size"),
        sync_interval_minutes=_num(pick("sync_interval_minutes", "SYNC_INTERVAL_MINUTES", 0), int,
                                   "sync_interval_minutes"),
        limits=limits)


def processing_config(kind: str, env: Mapping[str, str] | None = None, file_data: dict | None = None) -> dict:
    """[processing.<kind>] with PC_<KIND>_PROVIDER overriding the provider."""
    env = os.environ if env is None else env
    data = load_file() if file_data is None else file_data
    cfg = dict((data.get("processing") or {}).get(kind) or {})
    override = env.get(f"PC_{kind.upper()}_PROVIDER")
    if override:
        cfg["provider"] = override
    return cfg
