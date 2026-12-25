"""Command line. Prints counts, sizes and times only, never account ids or content."""

import argparse
import json
import logging
import os
import resource
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from pyiceberg.exceptions import CommitFailedException, ValidationException

from live_ranking.events import HourUnavailable, Source, SourceError
from live_ranking.jobs import archive_hours, fill, live_hours
from live_ranking.rows import TooManyRejects
from live_ranking.sources.archive import ArchiveSource
from live_ranking.sources.live import LiveSource
from live_ranking.storage.purge import GRACE, StorageDamaged, purge
from live_ranking.storage.schema import SCHEMAS
from live_ranking.storage.store import HOUR, StorageFull, Store, missing_hours
from live_ranking.verify import compare_hour

HOSTS: Final = ("jetstream.us-west.bsky.network", "jetstream.us-east.bsky.network")
KEY_VARIABLE: Final = "JETSTREAM_API_KEY"
EXPECTED: Final = (
    SourceError,
    HourUnavailable,
    TooManyRejects,
    StorageFull,
    StorageDamaged,
    # Another job changed the same data first. The work is still marked as open, so the next run repeats it.
    CommitFailedException,
    ValidationException,
)

log = logging.getLogger("live_ranking")


class JsonLines(logging.Formatter):
    """One JSON object per line, with the values passed in ``extra``."""

    _standard = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}

    def format(self, record: logging.LogRecord) -> str:
        extra = {key: value for key, value in vars(record).items() if key not in self._standard}
        moment = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        return json.dumps(
            {"time": moment, "level": record.levelname, "event": record.getMessage(), **extra}, default=str
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command. Returns 0 on success and 1 if the work is incomplete or a check failed."""
    options = _parser().parse_args(argv)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonLines())
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        with Store.local(options.data_dir, max_bytes=int(options.max_gb * 1e9)) as store:
            ok, result = options.run(store, options)
    except EXPECTED as error:
        log.error(
            "command failed",
            extra={"command": options.command, "kind": type(error).__name__, "reason": str(error)},
        )
        return 1
    print(json.dumps(result | {"peak_memory_mb": _peak_memory_mb()}, indent=2, default=str))
    return 0 if ok else 1


def _peak_memory_mb() -> int:
    unit = 1 if sys.platform == "darwin" else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit / 1e6)


def _collect(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    hours = options.hour or live_hours(store, datetime.now(UTC))
    return _fill(store, LiveSource(options.host), hours, options)


def _backfill(store: Store, options: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    hours = options.hour or archive_hours(store, datetime.now(UTC), options.days)
    with closing(_archive(options.host)) as source:
        complete, result = _fill(store, source, hours, options)
        return complete, result | _archive_use(source)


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
    }


def _archive(host: str) -> ArchiveSource:
    key = os.environ.get(KEY_VARIABLE, "").strip()
    if not key:
        raise SourceError(f"set {KEY_VARIABLE} to read the archive")
    return ArchiveSource(host, key)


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
    folder = os.environ.get("LIVE_RANKING_DATA_DIR")
    parser.add_argument(
        "--data-dir", type=Path, default=folder, required=folder is None, help="or LIVE_RANKING_DATA_DIR"
    )
    parser.add_argument(
        "--max-gb",
        type=float,
        default=float(os.environ.get("LIVE_RANKING_MAX_GB", "5")),
        help="stop writing at this size",
    )
    parser.add_argument("--host", choices=HOSTS, default=HOSTS[0])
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
    return parser


if __name__ == "__main__":
    sys.exit(main())
