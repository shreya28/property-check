"""
CSV connector: imports a file exported from a source (or the synthetic demo data).

Incremental behaviour: a CSV export is a full snapshot, so the cursor is the file's
SHA-256. An unchanged file is skipped entirely; a changed file is read in full, and the
sync engine stores only records whose content actually changed.
"""
import csv
import hashlib
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from .base import ConfigError, Connector, Page, RawRecord


class CsvConnector(Connector):
    kind = "csv"

    @property
    def path(self) -> Path:
        return Path(self.config.settings["path"])

    @property
    def page_size(self) -> int:
        return int(self.config.settings.get("page_size", 500))

    def check(self) -> None:
        if "path" not in self.config.settings:
            raise ConfigError(f"{self.source}: no CSV path configured.")
        if not self.path.is_file():
            raise ConfigError(f"{self.source}: CSV file not found ({self.path.name}).")

    def pages(self, cursor: str | None) -> Iterator[Page]:
        self.check()
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.watermark = digest
        self.data_as_of = datetime.fromtimestamp(self.path.stat().st_mtime, timezone.utc)
        if cursor == digest:
            return  # nothing changed since the last successful sync
        key = self.spec.schema.key
        with open(self.path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            columns = self.map_columns(c for c in (reader.fieldnames or []) if c)
            batch: list[RawRecord] = []
            for n, row in enumerate(reader, start=2):  # row 1 is the header
                data = {k: (v or "") for k, v in row.items() if k}
                batch.append(RawRecord(ref=(data.get(key) or "").strip(), data=data, row_number=n))
                if len(batch) >= self.page_size:
                    yield Page(batch, columns)
                    batch = []
            if batch or columns:
                yield Page(batch, columns)
