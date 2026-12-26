"""Physically removes records that users deleted, and data past its retention period.

Iceberg expires old snapshots in metadata only. The files they pointed to stay on storage, so a deleted post
would still be readable there. The purge rewrites the partitions that hold deleted rows, then lists each
table's files and removes the ones nothing refers to.
"""

import logging
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

import pyarrow as pa
import pyarrow.compute as pc
from pyiceberg.table import Table

from live_ranking.storage.current import (
    HOST_OVERLAP,
    REPEAT_WINDOW,
    RESYNC_SETTLES,
    Evidence,
    content,
    gather,
    judge,
    keys,
    last_keys,
)
from live_ranking.storage.schema import RECORDS, SCHEMAS
from live_ranking.storage.store import (
    HOUR,
    KEEP_VERSIONS,
    HourEntry,
    Store,
    count_old_versions,
    floor_hour,
    horizon,
)

log = logging.getLogger(__name__)

RETENTION: Final = timedelta(days=90)
# These only matter until the partitions they affect have been purged again.
SHORT_RETENTION: Final = {"resent": timedelta(days=14), "rejects": timedelta(days=14)}
RECENT: Final = timedelta(days=7)
RECENT_EVERY: Final = timedelta(hours=20)
OLDER_EVERY: Final = timedelta(days=6, hours=12)
CHUNK: Final = timedelta(hours=6)
# How many hours share one loading of the evidence, and how many days of deletes that may cover. Together they
# bound the memory of a run, also after the purge has not run for weeks.
BATCH_HOURS: Final = 120
MAX_SPAN: Final = timedelta(days=12)
# The archive removes deleted records from its own files every few hours. This margin is generous.
ARCHIVE_SETTLES: Final = timedelta(days=1)
# Files younger than this may belong to a write or a read that is still running.
GRACE: Final = KEEP_VERSIONS
READ_AT_ONCE: Final = 16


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
    """Hours that are committed together. Deletes seen in [since, through) are applied to them.

    ``complete`` says that no later deletes are known. Otherwise the hours stay due.
    """

    hours: list[datetime]
    since: datetime
    accounts_since: datetime
    through: datetime
    complete: bool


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
    waiting = list(_chunks(ledger, now, everything))
    started, slowest = clock(), 0.0
    # Oldest first, so that a first row is always rewritten before a later repeat of it is dropped.
    due = [hour for chunk in waiting for hour in chunk.hours]
    evidence, loaded = None, 0
    for number, chunk in enumerate(waiting):
        spent = clock() - started
        if budget is not None and number and spent + slowest > budget.total_seconds():
            report.hours_left = sum(len(left.hours) for left in waiting[number:])
            break
        if evidence is None or number == loaded:
            batch = _batch(waiting[number:])
            evidence, loaded = None, number + len(batch)  # frees the last one before loading the next
            evidence = gather(
                store,
                [hour for each in batch for hour in each.hours],
                RECORDS,
                since=min(each.since for each in batch),
                accounts_since=min(each.accounts_since for each in batch),
                through=max(each.through for each in batch),
                rewritten=due,
            )
        for name in RECORDS:
            store.replace_hours(name, chunk.hours, _rewritten(store, name, chunk, evidence, report))
        store.mark_purged(chunk.hours, chunk.through, now if chunk.complete else None, judged=ledger)
        report.hours += len(chunk.hours)
        slowest = max(slowest, clock() - started - spent)
    _drop_expired(store, now)
    for table in store.tables():
        files, size = remove_unreferenced(store, table, older_than=remove_before or now - GRACE)
        report.files_removed += files
        report.bytes_removed += size
    return report


def _due(entry: HourEntry, now: datetime, everything: bool) -> bool:
    if everything or entry.purged_at is None:
        return True
    every = RECENT_EVERY if now - entry.hour <= RECENT else OLDER_EVERY
    return now - entry.purged_at >= every


def _applied_through(entry: HourEntry) -> datetime:
    """Return up to when deletes are already applied to the stored rows of an hour."""
    if entry.purged_through is not None:
        return entry.purged_through
    if entry.source == "archive":
        return max(entry.hour, entry.collected_at - ARCHIVE_SETTLES)
    return entry.hour


def _chunks(ledger: Mapping[datetime, HourEntry], now: datetime, everything: bool) -> Iterator[_Chunk]:
    """Group due hours into runs of at most CHUNK, each with the deletes that have to be applied to it."""
    due = [hour for hour in sorted(ledger) if _due(ledger[hour], now, everything)]
    while due:
        start, size = due[0], 1
        while size < len(due) and due[size] == start + HOUR * size and HOUR * size < CHUNK:
            size += 1
        hours, due = due[:size], due[size:]
        since = min(_applied_through(ledger[hour]) for hour in hours) - 2 * RESYNC_SETTLES
        # The archive keeps records of accounts that were taken down, so those are looked up from the start.
        accounts_since = min(ledger[hour].purged_through or hour for hour in hours) - 2 * RESYNC_SETTLES
        known = horizon(ledger, start)
        through = max(hours[-1] + HOUR, min(known, floor_hour(since + MAX_SPAN)))
        yield _Chunk(hours, since, accounts_since, through, complete=through == known)


def _batch(waiting: list[_Chunk]) -> list[_Chunk]:
    """Return the next chunks that share one loading of the evidence."""
    size = hours = 0
    first, last = waiting[0].since, waiting[0].through
    for chunk in waiting:
        first, last = min(first, chunk.since), max(last, chunk.through)
        hours += len(chunk.hours)
        if size and (hours > BATCH_HOURS or last - first > MAX_SPAN):
            break
        size += 1
    return waiting[:size]


def _rewritten(
    store: Store, name: str, chunk: _Chunk, evidence: Evidence, report: PurgeReport
) -> Iterator[tuple[datetime, pa.Table]]:
    """Yield the new content of each hour that holds rows which no longer count. Keeps one hour in memory."""
    start, stop = chunk.hours[0], chunk.hours[-1] + HOUR
    stored = store.snapshot(name, start - HOUR, stop)
    edits = store.snapshot("post_edits", start, stop + REPEAT_WINDOW) if name == "posts" else None
    following = last_keys(stored, start)
    for hour in chunk.hours:
        end, before = hour + HOUR, following
        records = keys(stored, hour, end)
        following = records.filter(pc.greater_equal(records["seen_at"], end - HOST_OVERLAP))
        if not records.num_rows:
            continue
        kept = judge(name, records, hour, end, evidence, before=before, through=chunk.through)
        removed = records.num_rows - kept.num_rows
        edited = _updated(records, kept, "edited_at") if name == "posts" else 0
        if removed or edited or _updated(records, kept, "sent_again_at"):
            report.partitions_rewritten += 1
            report.posts_edited += edited
            if removed:
                report.rows_removed[name] = report.rows_removed.get(name, 0) + removed
            yield hour, content(stored, hour, kept, edits)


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
    applied = [_applied_through(entry) for hour, entry in store.ledger().items() if hour >= cutoff]
    # What expires early may still be evidence for hours that wait for their purge.
    needed = min(applied, default=now) - 2 * RESYNC_SETTLES
    for name in SCHEMAS:
        early = SHORT_RETENTION.get(name)
        store.drop_before(name, max(cutoff, floor_hour(min(now - early, needed))) if early else cutoff)
    store.update_ledger(lambda ledger: {hour: entry for hour, entry in ledger.items() if hour >= cutoff})


def remove_unreferenced(store: Store, table: Table, *, older_than: datetime) -> tuple[int, int]:
    """Expire all snapshots but the current one and remove the files that nothing refers to any more.

    Returns the number of files and bytes removed. Files changed after ``older_than`` are left alone.
    """
    if count_old_versions(table, older_than):
        table.maintenance.expire_snapshots().older_than(older_than).commit()
        table.refresh()
    referenced = {store.key(location) for location in referenced_files(table)}
    found = store.files(table)
    if missing := referenced - found.keys():
        raise StorageDamaged(f"{len(missing)} files of table {table.name()[-1]} are missing")
    unused = [item for key, item in found.items() if key not in referenced and item.changed_at < older_than]
    store.objects.remove(item.key for item in unused)
    return len(unused), sum(item.size for item in unused)


def referenced_files(table: Table) -> set[str]:
    """Return every data and metadata file that the current table metadata points to."""
    files = {table.metadata_location, *(entry.metadata_file for entry in table.metadata.metadata_log)}
    snapshots = table.metadata.snapshots
    files.update(snapshot.manifest_list for snapshot in snapshots)
    # Hundreds of tiny files. On S3, waiting for one after the other would take most of the time of a run.
    with ThreadPoolExecutor(READ_AT_ONCE) as pool:
        lists = pool.map(lambda snapshot: snapshot.manifests(table.io), snapshots)
        manifests = {manifest.manifest_path: manifest for found in lists for manifest in found}
        files.update(manifests)
        entries = pool.map(
            lambda manifest: manifest.fetch_manifest_entry(table.io, discard_deleted=True), manifests.values()
        )
        files.update(entry.data_file.file_path for found in entries for entry in found)
    return files
