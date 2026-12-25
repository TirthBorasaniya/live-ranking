"""Hour partitions in Iceberg tables, and the ledger that says which hours are complete."""

import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Self

import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as pafs
from pyiceberg.catalog import Catalog
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.exceptions import (
    CommitFailedException,
    NamespaceAlreadyExistsError,
    NoSuchTableError,
    TableAlreadyExistsError,
)
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.partitioning import UNPARTITIONED_PARTITION_SPEC
from pyiceberg.schema import Schema
from pyiceberg.table import Table

from live_ranking.events import from_us
from live_ranking.rows import ARROW_SCHEMAS
from live_ranking.storage.schema import BY_HOUR, LEDGER, PROPERTIES, SCHEMAS

HOUR: Final = timedelta(hours=1)
LEDGER_NAME: Final = "hours"
LEDGER_ARROW: Final = schema_to_pyarrow(LEDGER, include_field_ids=False)
LEDGER_ATTEMPTS: Final = 8

type Ledger = dict[datetime, HourEntry]


class StorageFull(Exception):
    """Stored data has reached the configured limit."""


@dataclass(frozen=True, slots=True)
class HourEntry:
    """What is known about one complete hour. An hour without an entry is treated as never collected.

    ``purged_through`` is the time up to which deletes have been applied to the stored rows of the hour.
    """

    hour: datetime
    source: str
    host: str
    first_seq: int
    last_seq: int
    events: int
    posts: int
    post_edits: int
    likes: int
    reposts: int
    deletes: int
    account_events: int
    resent: int
    rejects: int
    skipped: int
    collected_at: datetime
    purged_at: datetime | None = None
    purged_through: datetime | None = None


class Store:
    """Access to the tables. All writes replace whole hour partitions, so repeating one changes nothing."""

    def __init__(self, catalog: Catalog, *, namespace: str = "bluesky", max_bytes: int | None = None) -> None:
        self.catalog = catalog
        self.namespace = namespace
        self.max_bytes = max_bytes
        # Data files per hour, planned once per table version. Planning reads every manifest.
        self._index: dict[str, tuple[str, dict[datetime, list[str]]]] = {}

    @classmethod
    def local(cls, root: Path, *, max_bytes: int | None = None) -> Self:
        """Open a store in a private directory, with a SQLite catalog."""
        root = root.expanduser().resolve()
        (root / "warehouse").mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        catalog = SqlCatalog(
            "local", uri=f"sqlite:///{root / 'catalog.db'}", warehouse=f"file://{root / 'warehouse'}"
        )
        return cls(catalog, max_bytes=max_bytes)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.catalog.close()

    # ----- tables -----

    def table(self, name: str) -> Table:
        """Load a table with its latest metadata. Creates it on first use and updates an older one."""
        identifier = (self.namespace, name)
        ledger = name == LEDGER_NAME
        schema = LEDGER if ledger else SCHEMAS[name]
        # Ledger updates read all rows first, so a commit on top of someone else's must fail, not merge.
        properties = PROPERTIES | ({"commit.retry.num-retries": "0"} if ledger else {})
        try:
            return _migrated(self.catalog.load_table(identifier), schema, properties)
        except NoSuchTableError:
            pass
        with suppress(NamespaceAlreadyExistsError):
            self.catalog.create_namespace(self.namespace)
        try:
            spec = UNPARTITIONED_PARTITION_SPEC if ledger else BY_HOUR
            return self.catalog.create_table(identifier, schema, partition_spec=spec, properties=properties)
        except TableAlreadyExistsError:
            return self.catalog.load_table(identifier)

    def tables(self) -> list[Table]:
        """Return every table, the ledger last."""
        return [self.table(name) for name in (*SCHEMAS, LEDGER_NAME)]

    # ----- writes -----

    def write_hour(self, tables: Mapping[str, pa.Table], entry: HourEntry) -> None:
        """Store one hour. The ledger entry comes last: a crash before it leaves the hour to be redone."""
        self.check_space()

        def reopen(ledger: Ledger) -> Ledger:
            # No delete has been applied to the new rows of an hour that is collected again. The entry has to
            # say so before the first of them is written.
            if known := ledger.get(entry.hour):
                ledger[entry.hour] = replace(
                    known, collected_at=entry.collected_at, purged_at=None, purged_through=None
                )
            return ledger

        self.update_ledger(reopen)
        for name in SCHEMAS:
            self.replace_hours(name, [(entry.hour, tables[name])])
        self.update_ledger(lambda ledger: ledger | {entry.hour: entry})

    def replace_hours(self, name: str, rows: Iterable[tuple[datetime, pa.Table]]) -> None:
        """Make each table the whole content of its hour partition. Everything becomes visible in one commit.

        ``rows`` may be a generator: each table is written to storage before the next one is asked for.
        """
        with self.table(name).transaction() as transaction:
            for hour, new in rows:
                if self.files(name, hour, hour + HOUR):
                    transaction.overwrite(new, overwrite_filter=f"seen_hour == '{hour.isoformat()}'")
                elif new.num_rows:
                    transaction.append(new)

    def drop_before(self, name: str, cutoff: datetime) -> None:
        """Delete whole partitions older than ``cutoff``."""
        table = self.table(name)
        old = f"seen_hour < '{cutoff.isoformat()}'"
        if any(True for _ in table.scan(row_filter=old).plan_files()):
            table.delete(old)

    def check_space(self) -> None:
        """Raise StorageFull if the limit is reached. Checked before each hour is written."""
        if self.max_bytes is not None and (used := self.stored_bytes()) >= self.max_bytes:
            raise StorageFull(f"{used} bytes stored, limit is {self.max_bytes}")

    # ----- ledger -----

    def ledger(self) -> Ledger:
        """Return the entries of all complete hours, oldest first."""
        return _entries(self.table(LEDGER_NAME))

    def update_ledger(self, change: Callable[[Ledger], Ledger]) -> None:
        """Apply ``change`` to the latest ledger, starting again if another job commits first."""
        for attempt in range(LEDGER_ATTEMPTS):
            table = self.table(LEDGER_NAME)
            before = _entries(table)
            after = change(dict(before))
            if after == before:
                return
            rows = pa.Table.from_pylist([asdict(after[hour]) for hour in sorted(after)], LEDGER_ARROW)
            try:
                if before:
                    table.overwrite(rows)
                else:
                    table.append(rows)
                return
            except CommitFailedException:
                time.sleep(0.05 * 2**attempt)
        raise CommitFailedException(f"ledger update lost {LEDGER_ATTEMPTS} races")

    def mark_purged(self, through: Mapping[datetime, datetime], at: datetime, *, judged: Ledger) -> None:
        """Record how far deletes have been applied. Skips hours collected again since ``judged`` was read."""

        def change(ledger: Ledger) -> Ledger:
            for hour, moment in through.items():
                entry = ledger.get(hour)
                if entry and entry.collected_at == judged[hour].collected_at:
                    ledger[hour] = replace(entry, purged_at=at, purged_through=moment)
            return ledger

        self.update_ledger(change)

    # ----- reads -----

    def files(self, name: str, start: datetime, end: datetime) -> list[str]:
        """Return the data files of the hour partitions in [start, end)."""
        table = self.table(name)
        version, index = self._index.get(name, ("", {}))
        if version != table.metadata_location:
            index = {}
            for task in table.scan().plan_files():
                index.setdefault(from_us(task.file.partition[0]), []).append(task.file.file_path)
            self._index[name] = (table.metadata_location, index)
        return [path for hour, paths in index.items() if start <= hour < end for path in paths]

    def stored(self, name: str, start: datetime, end: datetime) -> ds.Dataset | pa.Table:
        """Open the rows of the hour partitions in [start, end) lazily, exactly as stored."""
        paths = self.files(name, start, end)
        if not paths:
            return ARROW_SCHEMAS[name].empty_table()
        filesystem, _ = open_location(paths[0])
        local = [open_location(path)[1] for path in paths]
        return ds.dataset(local, schema=ARROW_SCHEMAS[name], format="parquet", filesystem=filesystem)

    def stored_bytes(self) -> int:
        """Return the size of every file on storage, including ones no table refers to."""
        return sum(info.size for table in self.tables() for info in list_files(table.location()))


def horizon(ledger: Mapping[datetime, Any], hour: datetime) -> datetime:
    """Return the end of the unbroken run of complete hours that starts at ``hour``."""
    while hour in ledger:
        hour += HOUR
    return hour


def missing_hours(ledger: Mapping[datetime, Any], start: datetime, end: datetime) -> list[datetime]:
    """Return the hours in [start, end) without a ledger entry, oldest first."""
    hour, missing = start, []
    while hour < end:
        if hour not in ledger:
            missing.append(hour)
        hour += HOUR
    return missing


def floor_hour(moment: datetime) -> datetime:
    """Return the start of the UTC hour that contains ``moment``."""
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def open_location(location: str) -> tuple[pafs.FileSystem, str]:
    """Return the file system and path of a table location. Paths are used as written, never unquoted."""
    scheme, _, path = location.partition("://")
    if scheme == "file":
        return pafs.LocalFileSystem(), path
    if scheme == "s3":
        return pafs.S3FileSystem(), path
    raise ValueError(f"unsupported location: {scheme}")


def list_files(location: str) -> Iterable[pafs.FileInfo]:
    """List every file under a table location."""
    filesystem, path = open_location(location)
    found = filesystem.get_file_info(pafs.FileSelector(path, recursive=True, allow_not_found=True))
    return [info for info in found if info.type == pafs.FileType.File]


def _migrated(table: Table, wanted: Schema, properties: Mapping[str, str]) -> Table:
    """Add new optional columns and settings to an older table. Its rows have no value in the columns."""
    if not set(wanted.column_names) <= set(table.schema().column_names):
        with table.update_schema() as update:
            update.union_by_name(wanted)
    if not properties.items() <= table.properties.items():
        with table.transaction() as transaction:
            transaction.set_properties(dict(properties))
    return table


def _entries(table: Table) -> Ledger:
    found = table.scan().to_arrow().to_pylist()
    rows = [HourEntry(**{key: _utc(value) for key, value in row.items()}) for row in found]
    return {row.hour: row for row in sorted(rows, key=lambda row: row.hour)}


def _utc(value: Any) -> Any:
    return value.astimezone(UTC) if isinstance(value, datetime) else value
