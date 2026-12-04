"""
Matching configuration: algorithm version + thresholds, from config/matching.toml.

The file is a proposal. What the live system uses is the configuration activated in the
database (see pipeline.active_matching_config), so editing the file never silently
changes stored decisions.
"""
import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .engine import ALGORITHM_VERSION, Thresholds

DEFAULT_FILE = "config/matching.toml"


class MatchingConfigError(ValueError):
    pass


@dataclass(frozen=True)
class MatchingConfig:
    algorithm_version: str
    thresholds: Thresholds

    @property
    def config_hash(self) -> str:
        return config_hash(self.algorithm_version, self.thresholds)

    def as_dict(self) -> dict:
        return {"algorithm_version": self.algorithm_version, "thresholds": self.thresholds.as_dict(),
                "config_hash": self.config_hash}


def config_hash(version: str, thresholds: Thresholds) -> str:
    blob = json.dumps({"algorithm_version": version, "thresholds": thresholds.as_dict()}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def resolve_path(path: str | Path | None = None) -> Path:
    p = Path(path or os.environ.get("PC_MATCHING_CONFIG") or DEFAULT_FILE)
    if not p.is_absolute() and not p.exists():
        p = Path(__file__).resolve().parents[3] / p   # source checkout
    return p


def load_file(path: str | Path | None = None) -> MatchingConfig:
    """Read and validate a matching config file. A missing default file means built-in defaults."""
    p = resolve_path(path)
    if not p.exists():
        if path:
            raise MatchingConfigError(f"Matching config not found: {p}")
        return MatchingConfig(ALGORITHM_VERSION, Thresholds())
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise MatchingConfigError(f"{p.name}: {e}") from None
    unknown = set(data) - {"matching", "thresholds"}
    if unknown:
        raise MatchingConfigError(f"{p.name}: unknown sections {', '.join(sorted(unknown))}.")
    version = str(data.get("matching", {}).get("algorithm_version", ALGORITHM_VERSION))
    try:
        thresholds = Thresholds.from_dict(data.get("thresholds", {}))
    except (TypeError, ValueError) as e:
        raise MatchingConfigError(f"{p.name}: {e}") from None
    return MatchingConfig(version, thresholds)


def from_stored(version: str, thresholds: dict) -> MatchingConfig:
    return MatchingConfig(version, Thresholds.from_dict(thresholds))
