"""The scheduled jobs. Each looks at what is stored, does what is missing, and stops in time.

A job that could not do its work raises, so that Lambda counts an error. Alarms watch those counts.
"""

import os
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any, Final, Protocol

from live_ranking import logs
from live_ranking.aws.settings import ARCHIVE_KEY, READER_KEY, secret, setting
from live_ranking.feed.check import PostCheck
from live_ranking.feed.history import History
from live_ranking.feed.upkeep import forget_deleted_readers, refresh_list
from live_ranking.jobs import FillReport, archive_hours, fill, live_hours
from live_ranking.sources.archive import ArchiveSource
from live_ranking.sources.live import HOSTS, LiveSource
from live_ranking.storage.purge import purge as purge_store
from live_ranking.storage.store import HOUR, Store, floor_hour
from live_ranking.verify import compare_hour

# Time kept for finishing the last step and for writing the report.
MARGIN: Final = timedelta(minutes=1)
# The purge ends with listing all files and removing those that are no longer used.
PURGE_MARGIN: Final = timedelta(minutes=3)
COMPARED: Final = timedelta(minutes=10)

type Report = dict[str, Any]


class JobFailed(Exception):
    """Some of the work is still to be done, and not for lack of time."""


class Context(Protocol):
    """The part of Lambda's context object that the jobs use."""

    def get_remaining_time_in_millis(self) -> int: ...


def _job(run: Callable[[Store, timedelta], Report]) -> Callable[[Any, Context], Report]:
    """Give a job the store and the time it has left, and log what it did."""

    @wraps(run)
    def handler(_event: Any, context: Context) -> Report:
        log = logs.set_up()
        time_left = timedelta(milliseconds=context.get_remaining_time_in_millis())
        limit = int(float(setting("max_gb")) * 1e9)
        with Store.on_aws(
            setting("bucket"), setting("database"), os.environ["AWS_REGION"], max_bytes=limit
        ) as store:
            report = run(store, time_left)
        log.info("job done", extra={"job": run.__name__, "report": report})
        return {"job": run.__name__}

    return handler


@_job
def collect(store: Store, time_left: timedelta) -> Report:
    """Store the finished hours that are missing, from the live stream."""
    hours = live_hours(store, datetime.now(UTC))
    return _checked(fill(store, LiveSource(HOSTS[0]), hours, budget=time_left - MARGIN))


@_job
def backfill(store: Store, time_left: timedelta) -> Report:
    """Store older hours that are missing, from the archive."""
    hours = archive_hours(store, datetime.now(UTC), int(setting("days")))
    if not hours:
        return {"collected": 0, "left": 0}
    budget = time_left - MARGIN
    archive = ArchiveSource(HOSTS[0], secret(ARCHIVE_KEY), patience_s=budget.total_seconds() / 2)
    with closing(archive):
        report = fill(store, archive, hours, budget=budget)
        use = {"megabytes_downloaded": round(archive.bytes_read / 1e6), "quota_waits": archive.quota_waits}
        return _checked(report) | use | {"quota": asdict(archive.quota) if archive.quota else None}


@_job
def purge(store: Store, time_left: timedelta) -> Report:
    """Remove what users deleted, and the reading history of deleted accounts."""
    now = datetime.now(UTC)
    readers = forget_deleted_readers(store, History(store.objects, secret(READER_KEY).encode()), now)
    report = purge_store(store, now=now, budget=time_left - PURGE_MARGIN)
    return asdict(report) | {"readers_forgotten": readers}


@_job
def rank(store: Store, _time_left: timedelta) -> Report:
    """Publish a new list after a new hour was stored."""
    with closing(PostCheck()) as check:
        return refresh_list(store, check)


@_job
def compare(store: Store, _time_left: timedelta) -> Report:
    """Compare a part of a recent hour with Bluesky's other host, in case one of them loses data."""
    # Both hosts have had enough time to get everything, and both still have it.
    hour = floor_hour(datetime.now(UTC)) - 6 * HOUR
    if hour not in store.ledger():
        raise JobFailed("the hour to compare has not been collected")
    result = compare_hour(store, LiveSource(HOSTS[1]), hour, COMPARED)
    if not result.matches:
        raise JobFailed(f"the hosts differ: {asdict(result)}")
    return asdict(result) | {"difference": round(result.difference, 5)}


def _checked(report: FillReport) -> Report:
    if report.unavailable or report.failed:
        raise JobFailed(f"{len(report.unavailable)} hours unavailable, {len(report.failed)} failed")
    return {"collected": len(report.collected), "left": report.left, "stopped_by": report.stopped}
