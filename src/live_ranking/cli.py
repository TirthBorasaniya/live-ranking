"""Command line. Prints counts, sizes and times only, never account ids or content."""

import argparse
import asyncio
import json
import os
import resource
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import duckdb
from pyiceberg.exceptions import CommitFailedException, ValidationException

from live_ranking import logs, results
from live_ranking.events import HourUnavailable, Source, SourceError
from live_ranking.features import parity, stream
from live_ranking.feed import local, preferences
from live_ranking.feed.check import CheckFailed, PostCheck
from live_ranking.feed.history import History
from live_ranking.feed.publish import Account, NotPublished
from live_ranking.feed.upkeep import NothingToShow, refresh_list
from live_ranking.jobs import archive_hours, fill, live_hours
from live_ranking.ranking.events import DEFINITIONS, prepare
from live_ranking.rows import TooManyRejects
from live_ranking.serving import server
from live_ranking.sources.archive import ArchiveSource
from live_ranking.sources.live import HOSTS, LiveSource
from live_ranking.storage.current import DUCKDB
from live_ranking.storage.purge import GRACE, StorageDamaged, purge
from live_ranking.storage.schema import SCHEMAS
from live_ranking.storage.store import HOUR, StorageFull, Store, missing_hours
from live_ranking.verify import compare_hour

KEY_VARIABLE: Final = "JETSTREAM_API_KEY"
PASSWORD_VARIABLE: Final = "BLUESKY_APP_PASSWORD"  # noqa: S105
READER_KEY_VARIABLE: Final = "LIVE_RANKING_READER_KEY"
# On AWS, every request that waits for something has a function to itself.
ANSWERS_AT_ONCE: Final = 16


class Usage(Exception):
    """The command lacks something that it needs."""


EXPECTED: Final = (
    Usage,
    SourceError,
    HourUnavailable,
    TooManyRejects,
    StorageFull,
    StorageDamaged,
    CheckFailed,
    NothingToShow,
    NotPublished,
    results.NotReproducible,
    stream.JobFailed,
    parity.Unproven,
    # Another job changed the same data first. The work is still marked as open, so the next run repeats it.
    CommitFailedException,
    ValidationException,
)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command. Returns 0 on success and 1 if the work is incomplete or a check failed."""
    options = _parser().parse_args(argv)
    log = logs.set_up()
    try:
        origin = results.origin(options.write) if options.write else None
        if options.offline:
            ok, result = options.run(options)
        else:
            with _open(options) as store:
                ok, result = options.run(store, options)
        if origin:
            results.write(options.write, origin, result)
    except EXPECTED as error:
        log.error(
            "command failed",
            extra={"command": options.command, "kind": type(error).__name__, "reason": str(error)},
        )
        return 1
    print(json.dumps(result | {"peak_memory_mb": _peak_memory_mb()}, indent=2, default=str))
    return 0 if ok else 1


def _open(options: argparse.Namespace) -> Store:
    """Open the store on AWS if a bucket is given, and the local one otherwise."""
    limit = int(options.max_gb * 1e9)
    if options.bucket:
        return Store.on_aws(options.bucket, options.database, options.region, max_bytes=limit)
    if options.data_dir is None:
        raise Usage("give --data-dir or --bucket")
    return Store.local(options.data_dir, max_bytes=limit)


def _required(variable: str, purpose: str) -> str:
    value = os.environ.get(variable, "").strip()
    if not value:
        raise Usage(f"set {variable} {purpose}")
    return value


def _peak_memory_mb() -> int:
    unit = 1 if sys.platform == "darwin" else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit / 1e6)


def _collect(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    hours = options.hour or live_hours(store, datetime.now(UTC))
    return _fill(store, LiveSource(options.host), hours, options)


def _backfill(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    hours = options.hour or archive_hours(store, datetime.now(UTC), options.days)
    with closing(_archive(options.host)) as source:
        if options.dry_run:
            return True, _backfill_plan(source, hours[: options.max_hours])
        complete, result = _fill(store, source, hours, options)
        return complete, result | _archive_use(source)


def _backfill_plan(source: ArchiveSource, hours: list[datetime]) -> dict[str, Any]:
    """Say how much a backfill would download, and how long the quota of the key makes it take at least."""
    plan, quota = source.plan(hours), source.quota
    result: dict[str, Any] = {
        "hours": plan.hours,
        "hours_not_in_the_archive": plan.missing_from_archive,
        "gigabytes_to_download": round(plan.download_bytes / 1e9, 1),
        "events_in_the_archive": plan.events,
    }
    if quota:
        waiting = max(0, plan.download_bytes - quota.burst) / quota.per_second
        result |= {
            "quota_burst_gigabytes": round(quota.burst / 1e9, 1),
            "quota_megabytes_per_second": round(quota.per_second / 1e6, 1),
            "hours_needed_at_that_quota": round(waiting / 3600, 1),
        }
    return result


def _fill(
    store: Store, source: Any, hours: list[datetime], options: argparse.Namespace
) -> tuple[bool, dict[str, Any]]:
    todo = hours[: options.max_hours]
    budget = timedelta(minutes=options.budget_minutes) if options.budget_minutes else None
    report = fill(store, source, todo, budget=budget)
    return not (report.unavailable or report.failed), {
        "collected_hours": len(report.collected),
        "unavailable_hours": [hour.isoformat() for hour in report.unavailable],
        "failed_hours": [hour.isoformat() for hour in report.failed],
        "hours_left": len(hours) - len(todo) + report.left,
        "stopped_by": report.stopped,
        "megabytes_downloaded": round(source.bytes_read / 1e6, 1),
        "megabytes_stored": round(store.stored_bytes() / 1e6, 1),
    }


def _purge(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    now = datetime.now(UTC)
    before = now - timedelta(minutes=options.grace_minutes)
    budget = timedelta(minutes=options.budget_minutes) if options.budget_minutes else None
    report = purge(store, now=now, everything=options.all, remove_before=before, budget=budget)
    return True, asdict(report) | {"megabytes_stored": round(store.stored_bytes() / 1e6, 1)}


def _status(store: Store, _options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    ledger = store.ledger()
    result: dict[str, Any] = {
        "complete_hours": len(ledger),
        "megabytes_stored": round(store.stored_bytes() / 1e6, 1),
    }
    if ledger:
        first, last = min(ledger), max(ledger)
        entries = ledger.values()
        result |= {
            "first_hour": first,
            "last_hour": last,
            "missing_between": len(missing_hours(ledger, first, last + HOUR)),
            "never_purged": sum(entry.purged_at is None for entry in entries),
            "rows_collected": {name: sum(getattr(entry, name) for entry in entries) for name in SCHEMAS},
        }
    return True, result


def _verify(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    if options.hour not in store.ledger():
        raise HourUnavailable("this hour has not been collected")
    length = timedelta(minutes=options.minutes)
    use: dict[str, Any] = {}
    if options.against == "archive":
        with closing(_archive(options.host)) as archive:
            result = compare_hour(store, archive, options.hour, length)
            use = _archive_use(archive)
    else:
        other: Source = LiveSource(next(host for host in HOSTS if host != options.host))
        result = compare_hour(store, other, options.hour, length)
    return result.matches, asdict(result) | {
        "difference": round(result.difference, 5),
        "matches": result.matches,
        **use,
    }


def _archive_use(source: ArchiveSource) -> dict[str, Any]:
    """Report downloads and waiting. The byte quota of the archive limits how fast a long backfill can go."""
    return {
        "megabytes_downloaded": round(source.bytes_read / 1e6, 1),
        "archive_requests": source.requests,
        "quota_waits": source.quota_waits,
        "quota_wait_seconds": round(source.quota_wait_s),
        "quota": asdict(source.quota) if source.quota else None,
    }


def _archive(host: str) -> ArchiveSource:
    return ArchiveSource(host, _required(KEY_VARIABLE, "to read the archive"))


def _rank(store: Store, _options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    with closing(PostCheck()) as check:
        return True, refresh_list(store, check)


def _serve(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    service = local.service(
        store.objects,
        _required(READER_KEY_VARIABLE, "to a random text of 32 characters or more").encode(),
        publisher=options.publisher,
        contact=options.contact,
        hostname=options.hostname,
        ranker=options.ranker,
    )
    asyncio.run(server.run(service.handle, options.port, threads=ANSWERS_AT_ONCE))
    return True, {"stopped": True}


def _preferences(store: Store, _options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    return True, preferences.compare(store.objects)


def _forget(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    key = _required(READER_KEY_VARIABLE, "to find the records of a reader")
    return True, {"readers_forgotten": History(store.objects, key.encode()).forget([options.did])}


def _parity(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    end = options.start + HOUR * options.hours
    if missing := missing_hours(store.ledger(), options.start, end):
        raise HourUnavailable(f"{len(missing)} of these hours have not been collected")
    with duckdb.connect(config=DUCKDB | {"memory_limit": "4GB", "threads": 4}) as con:
        prepare(con, store, options.start, end)
        found = parity.check(con, DEFINITIONS)
    return True, {"first_hour": options.start.isoformat(), "hours": options.hours} | found


def _publish(options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    with closing(_account(options)) as account:
        return True, {"feed": account.publish(options.service)}


def _withdraw(options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    with closing(_account(options)) as account:
        account.withdraw()
        return True, {"withdrawn": account.feed_uri}


def _account(options: argparse.Namespace) -> Account:
    return Account(options.handle, _required(PASSWORD_VARIABLE, "to an app password of the account"))


def _whole_hour(text: str) -> datetime:
    try:
        hour = datetime.fromisoformat(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not a time: {text}") from error
    hour = hour.replace(tzinfo=UTC) if hour.tzinfo is None else hour.astimezone(UTC)
    if (hour.minute, hour.second, hour.microsecond) != (0, 0, 0):
        raise argparse.ArgumentTypeError("give a whole hour in UTC, such as 2026-12-24T22")
    return hour


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="live-ranking", description=__doc__)
    variables = os.environ
    folder = variables.get("LIVE_RANKING_DATA_DIR")
    parser.add_argument("--data-dir", type=Path, default=folder, help="or LIVE_RANKING_DATA_DIR")
    parser.add_argument(
        "--bucket", default=variables.get("LIVE_RANKING_BUCKET"), help="use the store in this S3 bucket"
    )
    parser.add_argument("--database", default=variables.get("LIVE_RANKING_DATABASE", "live_ranking"))
    parser.add_argument("--region", default=variables.get("AWS_REGION", "us-east-2"))
    parser.add_argument(
        "--max-gb",
        type=float,
        default=float(variables.get("LIVE_RANKING_MAX_GB", "5")),
        help="stop writing at this size",
    )
    parser.add_argument("--host", choices=HOSTS, default=HOSTS[0])
    parser.add_argument("--write", type=Path, metavar="FILE", help="also write the result to this file")
    parser.set_defaults(offline=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def filling(name: str, run: Any, text: str, budget: float | None) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=text)
        command.add_argument(
            "--hour", type=_whole_hour, action="append", help="collect this UTC hour, even if it is stored"
        )
        command.add_argument("--max-hours", type=int, help="stop after this many hours")
        command.add_argument(
            "--budget-minutes", type=float, default=budget, help="do not start an hour that may exceed this"
        )
        command.set_defaults(run=run)
        return command

    filling("collect", _collect, "store missing hours from the live stream", 12)
    backfill = filling("backfill", _backfill, "store older hours from the archive (needs an API key)", None)
    backfill.add_argument("--days", type=int, default=90)
    backfill.add_argument("--dry-run", action="store_true", help="only say how much there is to download")
    command = commands.add_parser("purge", help="remove deleted records and expired hours from storage")
    command.add_argument("--all", action="store_true", help="purge every hour, not only those that are due")
    command.add_argument(
        "--grace-minutes", type=float, default=GRACE.total_seconds() / 60, help="keep files changed since"
    )
    command.add_argument(
        "--budget-minutes", type=float, default=12, help="continue in the next run after this"
    )
    command.set_defaults(run=_purge)
    commands.add_parser("status", help="show what is stored").set_defaults(run=_status)
    command = commands.add_parser("verify", help="compare a stored hour with a second reading of it")
    command.add_argument("--hour", type=_whole_hour, required=True)
    command.add_argument("--against", choices=("other-host", "archive"), default="other-host")
    command.add_argument(
        "--minutes", type=int, choices=range(5, 61), default=60, metavar="5-60", help="compare only the start"
    )
    command.set_defaults(run=_verify)
    commands.add_parser("rank", help="publish a new list of popular posts").set_defaults(run=_rank)
    command = commands.add_parser("serve", help="answer requests for the feeds on this computer")
    command.add_argument("--publisher", required=True, help="account id that owns the feeds")
    command.add_argument("--contact", required=True, help="Bluesky handle for the privacy notice")
    command.add_argument("--hostname", default="localhost", help="name under which Bluesky reaches it")
    command.add_argument("--ranker", metavar="URL", help="adds the personal feed, from bluesky-ranker serve")
    command.add_argument("--port", type=int, default=8000)
    command.set_defaults(run=_serve)
    command = commands.add_parser(
        "parity", help="compute the features of stored hours with both engines and compare every value"
    )
    command.add_argument("--start", type=_whole_hour, required=True, help="first UTC hour")
    command.add_argument("--hours", type=int, default=1)
    command.set_defaults(run=_parity)
    commands.add_parser(
        "preferences", help="say whether readers like their own list more than the popular one"
    ).set_defaults(run=_preferences)
    command = commands.add_parser("forget", help="remove everything recorded about one reader")
    command.add_argument("did", help="account id, such as did:plc:...")
    command.set_defaults(run=_forget)
    command = commands.add_parser("publish", help="announce the feed on Bluesky, or move it to a new service")
    command.add_argument("--handle", required=True, help="Bluesky handle of the account that owns the feed")
    command.add_argument("--service", required=True, help="host name of the feed service")
    command.set_defaults(run=_publish, offline=True)
    command = commands.add_parser("withdraw", help="remove the feed from Bluesky")
    command.add_argument("--handle", required=True, help="Bluesky handle of the account that owns the feed")
    command.set_defaults(run=_withdraw, offline=True)
    return parser


if __name__ == "__main__":
    sys.exit(main())
