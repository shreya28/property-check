"""
Connector registry.

Each source registers a SourceSpec: its schema, which kind of record it feeds into the
matching engine (`feeds`), its default CSV file, and what official permission it still
needs. New sources are added by registering a spec; the matching engine is not touched.

  feeds="DORIS" | "DLRC" | "CERSAI" | "MCA21"  the records are normalised into that record
                                                type and used for matching and reports
  feeds=None                                    the records are stored and tracked (evidence,
                                                freshness) but not used for matching yet

Configuration comes from environment variables, per source (SRC = the source name):
  PC_SRC_CONNECTOR                csv (default) | api | disabled
  PC_SRC_CSV_PATH                 CSV file (default: PC_DATA_DIR/sources/<default file>)
  PC_SRC_API_BASE_URL             https base URL of an API we have been granted
  PC_SRC_API_RECORDS_PATH         path of the records endpoint (default /records)
  PC_SRC_API_AUTH                 none | bearer | header (default bearer)
  PC_SRC_API_TOKEN_ENV            name of the variable holding the secret (default PC_SRC_API_TOKEN)
  PC_SRC_API_KEY_HEADER           header name for auth=header (default X-Api-Key)
  PC_SRC_API_FIELD_MAP            JSON object mapping source field names to canonical names
  PC_SRC_API_PAGE_SIZE            records per page (default 200)
  PC_SRC_SYNC_INTERVAL_MINUTES    background sync interval; 0 = manual only (default 0)
"""
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .base import AuthConfig, ConfigError, Connector, ConnectorConfig
from .schemas import SourceSchema

ENGINE_RECORD_TYPES = ("DLRC", "DORIS", "CERSAI", "MCA21")  # the order the engine loads them in


@dataclass
class SourceSpec:
    source: str
    title: str
    schema: SourceSchema
    feeds: str | None
    csv_file: str | None = None
    permissions: str = ""                       # what official access is still needed
    factory: Callable[["SourceSpec", ConnectorConfig], Connector] | None = None  # custom connector
    extra: dict = field(default_factory=dict)


_SPECS: dict[str, SourceSpec] = {}


def register(spec: SourceSpec) -> SourceSpec:
    if not spec.source.isupper() or not spec.source.replace("_", "").isalnum() or len(spec.source) > 16:
        raise ValueError("Source names are 2-16 upper-case letters, digits or underscores.")
    if spec.feeds is not None and spec.feeds not in ENGINE_RECORD_TYPES:
        raise ValueError(f"feeds must be one of {ENGINE_RECORD_TYPES} or None.")
    _SPECS[spec.source] = spec
    return spec


def unregister(source: str) -> None:
    _SPECS.pop(source, None)


def specs() -> list[SourceSpec]:
    _load_builtins()
    return list(_SPECS.values())


def get(source: str) -> SourceSpec:
    _load_builtins()
    try:
        return _SPECS[source]
    except KeyError:
        raise KeyError(f"Unknown source {source!r}.") from None


_loaded = False


def _load_builtins() -> None:
    global _loaded
    if not _loaded:
        _loaded = True
        from . import cersai, dlrc, doris, mca21  # noqa: F401  (each registers itself)


# ---------------------------------------------------------------- configuration
def config_for(spec: SourceSpec, env: Mapping[str, str] | None = None, *, data_dir: str | Path | None = None,
               force_kind: str | None = None) -> ConnectorConfig:
    env = os.environ if env is None else env
    p = f"PC_{spec.source}_"
    kind = (force_kind or env.get(p + "CONNECTOR", "csv")).strip().lower()
    interval = int(env.get(p + "SYNC_INTERVAL_MINUTES", "0") or 0)
    if kind == "csv":
        base = Path(data_dir or env.get("PC_DATA_DIR", "data/demo"))
        path = env.get(p + "CSV_PATH") if not data_dir else None
        path = path or (str(base / "sources" / spec.csv_file) if spec.csv_file else "")
        return ConnectorConfig(spec.source, "csv", enabled=bool(path), settings={"path": path},
                               sync_interval_minutes=interval)
    if kind == "api":
        field_map = {}
        if env.get(p + "API_FIELD_MAP"):
            try:
                field_map = json.loads(env[p + "API_FIELD_MAP"])
            except json.JSONDecodeError:
                raise ConfigError(f"{spec.source}: {p}API_FIELD_MAP is not valid JSON.") from None
        base_url = env.get(p + "API_BASE_URL", "")
        return ConnectorConfig(
            spec.source, "api", enabled=bool(base_url),
            settings={"base_url": base_url, "records_path": env.get(p + "API_RECORDS_PATH", "/records"),
                      "page_size": int(env.get(p + "API_PAGE_SIZE", "200") or 200), "field_map": field_map},
            auth=AuthConfig(type=env.get(p + "API_AUTH", "bearer"),
                            secret_env=env.get(p + "API_TOKEN_ENV", p + "API_TOKEN"),
                            header=env.get(p + "API_KEY_HEADER", "X-Api-Key")),
            sync_interval_minutes=interval)
    return ConnectorConfig(spec.source, "disabled", enabled=False)


def build_connector(spec: SourceSpec, config: ConnectorConfig) -> Connector | None:
    """The connector for this config, or None when the source is disabled."""
    if not config.enabled:
        return None
    if spec.factory:
        return spec.factory(spec, config)
    if config.kind == "csv":
        from .csv_connector import CsvConnector
        return CsvConnector(spec, config)
    if config.kind == "api":
        from .http_connector import HttpJsonConnector
        return HttpJsonConnector(spec, config)
    return None
