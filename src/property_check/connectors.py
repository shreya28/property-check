"""
Source connectors. Each yields (source_ref, row) for one registry.

Only CSV connectors exist today, reading files shaped like each portal's output.
A live connector (an API feed or an agreed export) implements the same
`records()` method, so the pipeline doesn't change when real access arrives.
"""
import csv
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .matching.engine import SOURCE_FILES, SOURCE_KEYS

REQUIRED_COLUMNS = {
    "DORIS": {"registration_no", "registration_date", "deed_type", "first_party", "second_party",
              "property_description", "consideration_inr"},
    "DLRC": {"record_id", "village", "khasra_no", "area_bigha_biswa", "owner_name", "share", "mutation_date"},
    "CERSAI": {"security_interest_id", "borrower_name", "borrower_type", "secured_creditor", "amount_secured_inr",
               "date_of_creation", "date_of_satisfaction", "status", "asset_address"},
    "MCA21": {"cin", "company_name", "charge_id", "charge_holder", "amount_inr", "date_of_creation",
              "date_of_satisfaction", "status", "property_particulars"},
}


class ConnectorError(ValueError):
    pass


@dataclass
class CsvConnector:
    source: str
    path: Path

    def records(self) -> Iterator[tuple[str, dict]]:
        with open(self.path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            missing = REQUIRED_COLUMNS[self.source] - set(reader.fieldnames or [])
            if missing:
                raise ConnectorError(f"{self.path.name} is missing columns: {', '.join(sorted(missing))}")
            key = SOURCE_KEYS[self.source]
            for row in reader:
                ref = (row.get(key) or "").strip()
                if ref:
                    yield ref, {k: (v or "").strip() for k, v in row.items() if k}


def csv_connectors(data_dir: str | Path) -> list[CsvConnector]:
    src = Path(data_dir) / "sources"
    return [CsvConnector(s, src / f) for s, f in SOURCE_FILES.items()]
