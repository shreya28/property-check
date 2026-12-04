"""Source connectors: a common interface, CSV and HTTP implementations, and a registry of sources."""
from .base import (AuthConfig, AuthError, ConfigError, Connector, ConnectorConfig, ConnectorError,
                   CorruptImportError, Page, RawRecord, RetryPolicy, SchemaChangeError, TransientError)
from .registry import SourceSpec, build_connector, config_for, get, register, specs, unregister
from .schemas import Field, SourceSchema

__all__ = ["AuthConfig", "AuthError", "ConfigError", "Connector", "ConnectorConfig", "ConnectorError",
           "CorruptImportError", "Field", "Page", "RawRecord", "RetryPolicy", "SchemaChangeError", "SourceSchema",
           "SourceSpec", "TransientError", "build_connector", "config_for", "get", "register", "specs",
           "unregister"]
