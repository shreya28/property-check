"""
Record schemas: which fields a source must send, and what a valid value looks like.

Validation messages name the field and the rule, never the value, so rejection
reports and logs can't leak names, addresses or amounts.
"""
import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Field:
    name: str
    kind: str = "text"            # text | date | amount | enum | pattern
    required: bool = True         # the column must be present in the source
    allow_empty: bool = False
    fmt: str | None = None        # date format
    choices: tuple[str, ...] = ()
    pattern: str | None = None


@dataclass(frozen=True)
class SchemaDiff:
    missing: list[str]            # expected columns the source didn't send
    unexpected: list[str]         # columns the source sent that we don't know

    @property
    def missing_required(self) -> bool:
        return bool(self.missing)


@dataclass(frozen=True)
class SourceSchema:
    source: str
    key: str                      # the field holding the source's own record ID
    fields: tuple[Field, ...]
    version: str = "1"

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.fields)

    @property
    def required_columns(self) -> frozenset[str]:
        return frozenset(f.name for f in self.fields if f.required)

    @staticmethod
    def fingerprint(columns: Iterable[str]) -> str:
        return hashlib.sha256("|".join(sorted(columns)).encode()).hexdigest()

    def expected_fingerprint(self) -> str:
        return self.fingerprint(self.columns)

    def diff(self, columns: Iterable[str]) -> SchemaDiff:
        cols = set(columns)
        return SchemaDiff(missing=sorted(self.required_columns - cols),
                          unexpected=sorted(cols - set(self.columns)))

    def validate(self, row: dict, present: Iterable[str] | None = None) -> list[str]:
        """Return reasons the row is invalid (empty list = valid). Fields the source didn't send are skipped."""
        present = set(present) if present is not None else set(row)
        reasons = []
        if not (row.get(self.key) or "").strip():
            reasons.append(f"{self.key}: missing record ID")
        for f in self.fields:
            if f.name not in present:
                continue
            v = (row.get(f.name) or "").strip()
            if not v:
                if not f.allow_empty and f.name != self.key:
                    reasons.append(f"{f.name}: empty")
                continue
            if f.kind == "date":
                try:
                    datetime.strptime(v, f.fmt)
                except ValueError:
                    reasons.append(f"{f.name}: not a date in the expected format")
            elif f.kind == "amount":
                if not re.fullmatch(r"\d[\d,]*(\.\d{1,2})?", v):
                    reasons.append(f"{f.name}: not an amount")
            elif f.kind == "enum":
                if v not in f.choices:
                    reasons.append(f"{f.name}: not one of the allowed values")
            elif f.kind == "pattern":
                if not re.fullmatch(f.pattern, v):
                    reasons.append(f"{f.name}: wrong format")
        return reasons
