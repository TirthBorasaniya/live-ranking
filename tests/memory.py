"""A store that holds hour partitions as Arrow tables, enough for reads."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import cast

import pyarrow as pa
import pyarrow.dataset as ds

from live_ranking.events import Event, from_us
from live_ranking.rows import ARROW_SCHEMAS, HourRows
from live_ranking.storage.store import HOUR, Snapshot, floor_hour


class MemoryStore:
    def __init__(self, events: Iterable[Event]) -> None:
        hours: dict[datetime, HourRows] = {}
        for event in events:
            hour = floor_hour(from_us(event.seen_us))
            hours.setdefault(hour, HourRows(hour)).add(event)
        self.hours = {hour: rows.finish() for hour, rows in hours.items()}

    def ledger(self) -> dict[datetime, None]:
        """Every hour from the first event to the last one is complete, also those without an event."""
        hours = int((max(self.hours) - min(self.hours)) / HOUR) + 1
        return dict.fromkeys(min(self.hours) + HOUR * number for number in range(hours))

    def stored(self, name: str, start: datetime, end: datetime) -> pa.Table:
        found = [tables[name] for hour, tables in sorted(self.hours.items()) if start <= hour < end]
        return pa.concat_tables(found) if found else ARROW_SCHEMAS[name].empty_table()

    def snapshot(self, name: str, start: datetime, end: datetime) -> Snapshot:
        return cast(Snapshot, _MemorySnapshot(self, name))


@dataclass(frozen=True)
class _MemorySnapshot:
    store: MemoryStore
    name: str

    def rows(self, start: datetime, end: datetime) -> pa.Table:
        return self.store.stored(self.name, start, end)

    def scan(
        self, start: datetime, end: datetime, columns: Sequence[str], where: ds.Expression | None = None
    ) -> pa.RecordBatchReader:
        rows = self.rows(start, end)
        return (rows if where is None else rows.filter(where)).select(list(columns)).to_reader()
