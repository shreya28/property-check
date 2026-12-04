"""
Connector registry.

Each source registers a SourceSpec: its schema, which kind of record it feeds into the
matching engine (`feeds`), its default CSV file, and what official permission it still
needs. New sources are added by registering a spec; the matching engine is not touched.

  feeds="DORIS" | "DLRC" | "CERSAI" | "MCA21"  the records are normalised into that record
                                                type and used for matching and reports
  feeds=None                                    the records are stored and tracked (evidence,
                                                freshness) but not used for matching yet

Configuration comes from the central file config/integrations.toml, with environment
variables taking precedence (see property_check.integrations and docs/INTEGRATIONS.md).
Modes: csv (CSV import) | api (authorised API; needs authorization_ref and base_url) | disabled.
"""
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
               force_kind: str | None = None, file_data: dict | None = None) -> ConnectorConfig:
    """Build a connector config from the central integration config (file + environment)."""
    from ..integrations import IntegrationConfigError, source_integration
    env = os.environ if env is None else env
    try:
        si = source_integration(spec.source, env, file_data)
    except IntegrationConfigError as e:
        raise ConfigError(str(e)) from None
    kind = (force_kind or si.mode).strip().lower()
    common = {"sync_interval_minutes": si.sync_interval_minutes, "authorization_ref": si.authorization_ref,
              "limits": si.limits}
    if kind == "csv":
        base = Path(data_dir or env.get("PC_DATA_DIR", "data/demo"))
        path = si.csv_path if not data_dir else ""
        path = path or (str(base / "sources" / spec.csv_file) if spec.csv_file else "")
        return ConnectorConfig(spec.source, "csv", enabled=bool(path), settings={"path": path}, **common)
    if kind == "api":
        return ConnectorConfig(
            spec.source, "api", enabled=bool(si.base_url),
            settings={"base_url": si.base_url, "records_path": si.records_path, "page_size": si.page_size,
                      "field_map": si.field_map},
            auth=AuthConfig(type=si.auth, secret_env=si.token_env, header=si.key_header), **common)
    return ConnectorConfig(spec.source, "disabled", enabled=False, **common)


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
