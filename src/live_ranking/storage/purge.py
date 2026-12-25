"""Physically removes records that users deleted, and data past its retention period.

Iceberg expires old snapshots in metadata only. The files they pointed to stay on storage, so a deleted post
would still be readable there. The purge rewrites the partitions that hold deleted rows, then lists each
table's files and removes the ones nothing refers to.
"""

import logging
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

import pyarrow as pa
from pyiceberg.table import Table

from live_ranking.storage.current import RESYNC_SETTLES, content, judge, resync_sightings
from live_ranking.storage.schema import RECORDS, SCHEMAS
from live_ranking.storage.store import HOUR, HourEntry, Store, floor_hour, horizon, list_files, open_location

log = logging.getLogger(__name__)

RETENTION: Final = timedelta(days=90)
# These only matter until the partitions they affect have been purged again.
SHORT_RETENTION: Final = {"resent": timedelta(days=14), "rejects": timedelta(days=14)}
RECENT: Final = timedelta(days=7)
RECENT_EVERY: Final = timedelta(hours=20)
OLDER_EVERY: Final = timedelta(days=6, hours=12)
CHUNK: Final = timedelta(hours=6)
# Files younger than this may belong to a write or a read that is still running.
GRACE: Final = timedelta(hours=2)


class StorageDamaged(Exception):
    """A file that a table refers to is missing. Nothing is removed until someone has looked."""


@dataclass(slots=True)
class PurgeReport:
    """Counts only, so that it can be logged and shown."""

    hours: int = 0
    hours_left: int = 0
    partitions_rewritten: int = 0
    rows_removed: dict[str, int] = field(default_factory=dict)
    posts_edited: int = 0
    files_removed: int = 0
    bytes_removed: int = 0


@dataclass(frozen=True, slots=True)
class _Chunk:
    """Hours that are committed together. Deletes seen in [since, through) are applied to them."""

    hours: list[datetime]
    through: datetime
    since: datetime


def purge(
    store: Store,
    *,
    now: datetime,
    everything: bool = False,
    remove_before: datetime | None = None,
    budget: timedelta | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> PurgeReport:
    """Apply deletes to the hours that are due, drop expired hours, then remove unreferenced files.

    Every step can be repeated: a crash leaves the hours marked as not purged, and the next run redoes them.
    ``remove_before`` protects files changed since then; it defaults to GRACE before ``now``. With a
    ``budget`` the run stops before a chunk that might exceed it, and the next run goes on from there.
    """
    report = PurgeReport()
    ledger = store.ledger()
    chunks = [
        _Chunk(
            hours, through, min(ledger[hour].purged_through or hour for hour in hours) - 2 * RESYNC_SETTLES
        )
        for hours, through in _chunks(ledger, now, everything)
    ]
    if chunks:
        since = min(chunk.since for chunk in chunks) - RESYNC_SETTLES
        due = [hour for chunk in chunks for hour in chunk.hours]
        sightings = resync_sightings(store, since, max(chunk.through for chunk in chunks), due)
    started, slowest = clock(), 0.0
    # Oldest first, so that a first row is always rewritten before a later repeat of it is dropped.
    for number, chunk in enumerate(chunks):
        spent = clock() - started
        if budget is not None and number and spent + slowest > budget.total_seconds():
            report.hours_left = sum(len(left.hours) for left in chunks[number:])
            break
        for name, kind in RECORDS.items():
            store.replace_hours(name, _rewritten(store, name, chunk, sightings[kind], report))
        store.mark_purged(dict.fromkeys(chunk.hours, chunk.through), now, judged=ledger)
        report.hours += len(chunk.hours)
        slowest = max(slowest, clock() - started - spent)
    # Only now: what expires early may be evidence that the rows above needed.
    _drop_expired(store, now)
    for table in store.tables():
        files, size = remove_unreferenced(table, older_than=remove_before or now - GRACE)
        report.files_removed += files
        report.bytes_removed += size
    return report


def _due(entry: HourEntry, now: datetime, everything: bool) -> bool:
    if everything or entry.purged_at is None:
        return True
    every = RECENT_EVERY if now - entry.hour <= RECENT else OLDER_EVERY
    return now - entry.purged_at >= every


def _chunks(
    ledger: Mapping[datetime, HourEntry], now: datetime, everything: bool
) -> Iterator[tuple[list[datetime], datetime]]:
    """Group due hours into runs of at most CHUNK, each with how far deletes are known for it."""
    due = [hour for hour in sorted(ledger) if _due(ledger[hour], now, everything)]
    while due:
        start, size = due[0], 1
        while size < len(due) and due[size] == start + HOUR * size and HOUR * size < CHUNK:
            size += 1
        yield due[:size], horizon(ledger, start)
        due = due[size:]


def _rewritten(
    store: Store, name: str, chunk: _Chunk, sightings: pa.Table, report: PurgeReport
) -> Iterator[tuple[datetime, pa.Table]]:
    """Yield the new content of each hour that holds rows which no longer count. Keeps one hour in memory."""
    columns = ["seq", "sent_again_at", *(["edited_at"] if name == "posts" else [])]
    for hour in chunk.hours:
        source = store.stored(name, hour, hour + HOUR)
        before = source.select(columns) if isinstance(source, pa.Table) else source.to_table(columns=columns)
        if not before.num_rows:
            continue
        kept = judge(
            store, name, hour, hour + HOUR, through=chunk.through, since=chunk.since, sightings=sightings
        )
        removed = before.num_rows - kept.num_rows
        edited = _updated(before, kept, "edited_at") if name == "posts" else 0
        if removed or edited or _updated(before, kept, "sent_again_at"):
            report.partitions_rewritten += 1
            report.posts_edited += edited
            if removed:
                report.rows_removed[name] = report.rows_removed.get(name, 0) + removed
            yield hour, content(store, name, hour, kept)


def _updated(before: pa.Table, kept: pa.Table, column: str) -> int:
    """Count the kept rows with a value in ``column`` that is not the stored one yet."""
    known = kept.filter(kept[column].is_valid())
    if not known.num_rows:
        return 0
    was = dict(zip(before["seq"].to_pylist(), before[column].to_pylist(), strict=True))
    return sum(
        was[seq] != value
        for seq, value in zip(known["seq"].to_pylist(), known[column].to_pylist(), strict=True)
    )


def _drop_expired(store: Store, now: datetime) -> None:
    """Drop partitions past retention, data before ledger so that a crash cannot orphan stored rows."""
    cutoff = floor_hour(now - RETENTION)
    for name in SCHEMAS:
        store.drop_before(name, floor_hour(now - SHORT_RETENTION.get(name, RETENTION)))
    store.update_ledger(lambda ledger: {hour: entry for hour, entry in ledger.items() if hour >= cutoff})


def remove_unreferenced(table: Table, *, older_than: datetime) -> tuple[int, int]:
    """Expire all snapshots but the current one and remove the files that nothing refers to any more.

    Returns the number of files and bytes removed. Files changed after ``older_than`` are left alone.
    """
    current_id = table.metadata.current_snapshot_id
    limit = older_than.timestamp() * 1000
    snapshots = table.metadata.snapshots
    old = [s.snapshot_id for s in snapshots if s.snapshot_id != current_id and s.timestamp_ms < limit]
    if old:
        table.maintenance.expire_snapshots().by_ids(old).commit()
        table.refresh()
    referenced = {open_location(location)[1] for location in referenced_files(table)}
    filesystem, _ = open_location(table.location())
    found = {info.path: info for info in list_files(table.location())}
    if missing := referenced - found.keys():
        raise StorageDamaged(f"{len(missing)} files of table {table.name()[-1]} are missing")
    files = size = 0
    for path, info in found.items():
        if path not in referenced and info.mtime is not None and info.mtime < older_than:
            filesystem.delete_file(path)
            files += 1
            size += info.size
    return files, size


def referenced_files(table: Table) -> set[str]:
    """Return every data and metadata file that the current table metadata points to."""
    files = {table.metadata_location, *(entry.metadata_file for entry in table.metadata.metadata_log)}
    manifests = {}
    for snapshot in table.metadata.snapshots:
        files.add(snapshot.manifest_list)
        manifests.update({manifest.manifest_path: manifest for manifest in snapshot.manifests(table.io)})
    for path, manifest in manifests.items():
        files.add(path)
        files.update(
            entry.data_file.file_path
            for entry in manifest.fetch_manifest_entry(table.io, discard_deleted=True)
        )
    return files
