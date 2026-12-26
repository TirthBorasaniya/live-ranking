"""Hour partitions in Iceberg tables, and the ledger that says which hours are complete."""

import itertools
import os
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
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
from pyiceberg.expressions.parser import parse
from pyiceberg.io.pyarrow import _dataframe_to_data_files, schema_to_pyarrow
from pyiceberg.manifest import DataFile
from pyiceberg.partitioning import UNPARTITIONED_PARTITION_SPEC
from pyiceberg.schema import Schema
from pyiceberg.table import Table
from pyiceberg.table.snapshots import Operation

from live_ranking.events import from_us
from live_ranking.objects import Bucket, Folder, Item, Objects
from live_ranking.rows import ARROW_SCHEMAS
from live_ranking.storage.schema import BY_HOUR, LEDGER, PROPERTIES, SCHEMAS

HOUR: Final = timedelta(hours=1)
LEDGER_NAME: Final = "hours"
LEDGER_ARROW: Final = schema_to_pyarrow(LEDGER, include_field_ids=False)
LEDGER_ATTEMPTS: Final = 8
# A job that began with an older version of a table can still read it for this long. No job runs longer.
KEEP_VERSIONS: Final = timedelta(hours=2)
# PyIceberg copies the list of versions many times in every commit, so the list has to stay short.
MAX_OLD_VERSIONS: Final = 20
# Files of these tables hold up to a million rows, and reading several at once takes a lot of memory. The
# others are small. For those, waiting for one after the other would take longest.
LARGE: Final = frozenset({"posts", "likes", "reposts"})
# All tables are below this folder of the data directory or bucket.
WAREHOUSE: Final = "warehouse/"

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


@dataclass(frozen=True, slots=True)
class Snapshot:
    """The hour partitions of a table in [start, end), all in the same version of the table."""

    name: str
    start: datetime
    end: datetime
    files: Mapping[datetime, list[str]]
    filesystem: pafs.FileSystem

    def rows(self, start: datetime, end: datetime) -> ds.Dataset | pa.Table:
        """Open the rows of the hours in [start, end) lazily, exactly as stored."""
        if start < end and not (self.start <= start and end <= self.end):
            raise ValueError(f"{self.name} was not planned for this period")
        paths = [path for hour in sorted(self.files) if start <= hour < end for path in self.files[hour]]
        if not paths:
            return ARROW_SCHEMAS[self.name].empty_table()
        return ds.dataset(paths, ARROW_SCHEMAS[self.name], format="parquet", filesystem=self.filesystem)

    def scan(
        self, start: datetime, end: datetime, columns: Sequence[str], where: ds.Expression | None = None
    ) -> pa.RecordBatchReader:
        """Stream some columns of the hours in [start, end). The stream can be read once."""
        rows = self.rows(start, end)
        if isinstance(rows, pa.Table):
            return rows.select(list(columns)).to_reader()
        files = 1 if self.name in LARGE else 16
        scanner = rows.scanner(
            columns=list(columns), filter=where, batch_readahead=2, fragment_readahead=files
        )
        return scanner.to_reader()


class Store:
    """Access to the tables. All writes replace whole hour partitions, so repeating one changes nothing."""

    def __init__(
        self,
        catalog: Catalog,
        objects: Objects,
        filesystem: pafs.FileSystem,
        root: str,
        *,
        namespace: str = "bluesky",
        max_bytes: int | None = None,
    ) -> None:
        """``root`` is the location of ``objects`` as the catalog writes it. It ends with a slash."""
        self.catalog = catalog
        self.objects = objects
        self.filesystem = filesystem
        self.root = root
        self.namespace = namespace
        self.max_bytes = max_bytes
        self._used: int | None = None

    @classmethod
    def local(cls, folder: Path, *, max_bytes: int | None = None) -> Self:
        """Open a store in a private directory, with a SQLite catalog."""
        folder = folder.expanduser().resolve()
        (folder / WAREHOUSE).mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
        root = f"file://{folder}/"
        catalog = SqlCatalog(
            "local", uri=f"sqlite:///{folder / 'catalog.db'}", warehouse=root + WAREHOUSE.rstrip("/")
        )
        return cls(catalog, Folder(folder), pafs.LocalFileSystem(), root, max_bytes=max_bytes)

    @classmethod
    def on_aws(cls, bucket: str, database: str, region: str, *, max_bytes: int | None = None) -> Self:
        """Open the tables of a Glue database, with their files in an S3 bucket.

        Credentials come from the environment.
        """
        import boto3
        from botocore.config import Config
        from pyiceberg.catalog.glue import GlueCatalog

        root = f"s3://{bucket}/"
        properties = {"client.region": region, "warehouse": root + WAREHOUSE.rstrip("/")}
        options: dict[str, Any] = {"region": region}
        # Tests replace AWS with this variable. boto3 follows it by itself, but pyarrow has to be told.
        if endpoint := os.environ.get("AWS_ENDPOINT_URL"):
            properties["s3.endpoint"] = options["endpoint_override"] = endpoint
        limits = Config(connect_timeout=5, read_timeout=60, retries={"mode": "standard", "max_attempts": 5})
        client = boto3.client("s3", region_name=region, config=limits)
        files = pafs.S3FileSystem(**options, retry_strategy=pafs.AwsStandardS3RetryStrategy(max_attempts=5))
        catalog = GlueCatalog("aws", **properties)
        return cls(catalog, Bucket(bucket, client), files, root, namespace=database, max_bytes=max_bytes)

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
        # On AWS the database already exists, and jobs may not create one.
        if not self.catalog.namespace_exists(self.namespace):
            with suppress(NamespaceAlreadyExistsError):
                self.catalog.create_namespace(self.namespace)
        try:
            spec = UNPARTITIONED_PARTITION_SPEC if ledger else BY_HOUR
            return self.catalog.create_table(identifier, schema, partition_spec=spec, properties=properties)
        except TableAlreadyExistsError:
            return self.catalog.load_table(identifier)

    def _trimmed(self, name: str) -> Table:
        """Load a table for a change, and first forget its old versions if there are many."""
        table = self.table(name)
        limit = datetime.now(UTC) - KEEP_VERSIONS
        if count_old_versions(table, limit) < MAX_OLD_VERSIONS:
            return table
        # Another job may be changing the table. Then the next change trims it.
        with suppress(CommitFailedException):
            table.maintenance.expire_snapshots().older_than(limit).commit()
        return self.table(name)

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
            self.replace_hours(name, [entry.hour], [(entry.hour, tables[name])])
        self.update_ledger(lambda ledger: ledger | {entry.hour: entry})

    def replace_hours(
        self, name: str, hours: Sequence[datetime], rows: Iterable[tuple[datetime, pa.Table]]
    ) -> None:
        """Make each table the whole content of its hour partition. Everything becomes visible in one commit.

        ``hours`` are the hours that ``rows`` may hold. ``rows`` may be a generator: each table is written to
        storage before the next one is asked for.
        """
        table = self._trimmed(name)
        stored = _files_by_hour(table, min(hours), max(hours) + HOUR)
        number = itertools.count()
        with table.transaction() as transaction:
            # One step for all hours. Appending would let two jobs store the same new hour side by side.
            change = transaction.update_snapshot().overwrite()
            change._isolation_operation = Operation.OVERWRITE
            changed = False
            for hour, new in rows:
                change.delete_by_predicate(parse(f"seen_hour == '{hour.isoformat()}'"))
                for file in stored.get(hour, []):
                    change.delete_data_file(file)
                    changed = True
                if new.num_rows:
                    for file in _dataframe_to_data_files(
                        transaction.table_metadata, new, table.io, change.commit_uuid, number
                    ):
                        change.append_data_file(file)
                        if self._used is not None:
                            self._used += file.file_size_in_bytes
                    changed = True
            if changed:
                change.commit()

    def drop_before(self, name: str, cutoff: datetime) -> None:
        """Delete whole partitions older than ``cutoff``."""
        table = self.table(name)
        old = f"seen_hour < '{cutoff.isoformat()}'"
        if any(True for _ in table.scan(row_filter=old).plan_files()):
            table.delete(old)

    def check_space(self) -> None:
        """Raise StorageFull if the limit is reached. Checked before each hour is written.

        All files are listed only once. After that, what this store writes is added to the sum.
        """
        if self.max_bytes is None:
            return
        if self._used is None:
            self._used = self.stored_bytes()
        if self._used >= self.max_bytes:
            raise StorageFull(f"{self._used} bytes stored, limit is {self.max_bytes}")

    # ----- ledger -----

    def ledger(self) -> Ledger:
        """Return the entries of all complete hours, oldest first."""
        return _entries(self.table(LEDGER_NAME))

    def update_ledger(self, change: Callable[[Ledger], Ledger]) -> None:
        """Apply ``change`` to the latest ledger, starting again if another job commits first."""
        for attempt in range(LEDGER_ATTEMPTS):
            table = self._trimmed(LEDGER_NAME)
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

    def mark_purged(
        self, hours: Iterable[datetime], through: datetime, at: datetime | None, *, judged: Ledger
    ) -> None:
        """Record how far deletes have been applied. Skips hours collected again since ``judged`` was read.

        ``at`` is None if later deletes are known but not applied yet. The hours then stay due.
        """
        marked = set(hours)

        def change(ledger: Ledger) -> Ledger:
            for hour in marked & ledger.keys():
                if ledger[hour].collected_at == judged[hour].collected_at:
                    ledger[hour] = replace(ledger[hour], purged_at=at, purged_through=through)
            return ledger

        self.update_ledger(change)

    # ----- reads -----

    def snapshot(self, name: str, start: datetime, end: datetime) -> Snapshot:
        """Find the files of the hour partitions in [start, end). Reads through it need no more planning."""
        files = _files_by_hour(self.table(name), start, end) if start < end else {}
        paths = {hour: [_path(file.file_path) for file in found] for hour, found in files.items()}
        return Snapshot(name, start, end, paths, self.filesystem)

    def stored(self, name: str, start: datetime, end: datetime) -> ds.Dataset | pa.Table:
        """Open the rows of the hour partitions in [start, end) lazily, exactly as stored."""
        return self.snapshot(name, start, end).rows(start, end)

    # ----- files -----

    def key(self, location: str) -> str:
        """Return the key of a file that the catalog or a table refers to."""
        if not location.startswith(self.root):
            raise ValueError("a table refers to a file outside of this store")
        return location.removeprefix(self.root)

    def files(self, table: Table) -> dict[str, Item]:
        """Return every file of a table by key, including those that it no longer refers to."""
        return {item.key: item for item in self.objects.items(self.key(table.location()) + "/")}

    def stored_bytes(self) -> int:
        """Return the size of every file on storage, including ones no table refers to."""
        return sum(item.size for item in self.objects.items(WAREHOUSE))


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


def count_old_versions(table: Table, limit: datetime) -> int:
    """Count the snapshots made before ``limit``, except the current one, which always stays."""
    current, limit_ms = table.metadata.current_snapshot_id, limit.timestamp() * 1000
    return sum(s.snapshot_id != current and s.timestamp_ms < limit_ms for s in table.metadata.snapshots)


def _files_by_hour(table: Table, start: datetime, end: datetime) -> dict[datetime, list[DataFile]]:
    """Return the data files of the hours in [start, end). The filter also skips metadata of other hours."""
    hours: dict[datetime, list[DataFile]] = {}
    period = f"seen_hour >= '{start.isoformat()}' and seen_hour < '{end.isoformat()}'"
    for task in table.scan(row_filter=period).plan_files():
        hours.setdefault(from_us(task.file.partition[0]), []).append(task.file)
    return hours


def _path(location: str) -> str:
    """Return the path that pyarrow uses for a location. It is taken as written, never unquoted."""
    return location.partition("://")[2]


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
