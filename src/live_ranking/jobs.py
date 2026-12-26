"""The collector: fills missing hours from a source, one complete hour at a time."""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from live_ranking.events import HourUnavailable, Source, SourceBusy, SourceError
from live_ranking.rows import HourRows, TooManyRejects
from live_ranking.storage.schema import SCHEMAS
from live_ranking.storage.store import HOUR, HourEntry, Store, floor_hour, missing_hours

log = logging.getLogger(__name__)

# The live stream looks back 36 hours. One hour of margin keeps a slow run inside it.
LIVE_WINDOW: Final = timedelta(hours=35)
# An hour is read only after it has ended by this much, so that late writes on the host are visible.
SETTLE: Final = timedelta(minutes=2)
# One hour can be damaged. If the next one fails as well, the source itself is probably down.
MAX_FAILED_IN_A_ROW: Final = 2


@dataclass(slots=True)
class FillReport:
    """What one run did. ``stopped`` says why hours were left over, if any were."""

    collected: list[datetime] = field(default_factory=list)
    unavailable: list[datetime] = field(default_factory=list)
    failed: list[datetime] = field(default_factory=list)
    left: int = 0
    stopped: str | None = None


def entry_for(rows: HourRows, *, source: str, host: str, at: datetime) -> HourEntry:
    """Build the ledger entry of a finished hour."""
    counts: dict[str, Any] = {name: rows.counts[name] for name in SCHEMAS}
    return HourEntry(
        hour=rows.hour, source=source, host=host, first_seq=rows.first_seq, last_seq=rows.last_seq,
        events=rows.events, skipped=rows.counts["skipped"], collected_at=at, **counts,
    )  # fmt: skip


def live_hours(store: Store, now: datetime) -> list[datetime]:
    """Return the finished hours that are missing and still on the live stream, oldest first."""
    last = floor_hour(now - SETTLE)
    return missing_hours(store.ledger(), max(floor_hour(now - LIVE_WINDOW) + HOUR, last - LIVE_WINDOW), last)


def archive_hours(store: Store, now: datetime, days: int) -> list[datetime]:
    """Return the missing hours of the last ``days`` days: newest day first, in order within a day.

    Hours that are still on the live stream are left to it. The archive gets them some time later.
    """
    last = floor_hour(now - LIVE_WINDOW) + HOUR
    missing = missing_hours(store.ledger(), last - timedelta(days=days), last)
    return sorted(missing, key=lambda hour: (-hour.toordinal(), hour))


def fill(
    store: Store,
    source: Source,
    hours: Iterable[datetime],
    *,
    budget: timedelta | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FillReport:
    """Collect each hour in turn and stop before the time budget would be exceeded.

    An hour is stored only when it was read to its end. One that the source cannot serve, or that cannot be
    read, is reported and skipped, so that it does not block the hours after it.
    """
    report, started, slowest, failed_in_a_row = FillReport(), clock(), 0.0, 0
    pending = list(hours)
    for number, hour in enumerate(pending):
        spent = clock() - started
        if budget is not None and number and spent + slowest > budget.total_seconds():
            report.left, report.stopped = len(pending) - number, "time budget"
            break
        rows = HourRows(hour)
        try:
            for event in source.events(rows.start_us, rows.end_us):
                rows.add(event)
            if not rows.events:
                raise HourUnavailable("the source returned no events")
            tables = rows.finish()
        except HourUnavailable as error:
            log.warning("hour unavailable", extra={"hour": hour.isoformat(), "reason": str(error)})
            report.unavailable.append(hour)
            continue
        except SourceBusy as error:
            log.info("source busy", extra={"hour": hour.isoformat(), "reason": str(error)})
            report.left, report.stopped = len(pending) - number, "source busy"
            break
        except (SourceError, TooManyRejects) as error:
            log.error(
                "hour failed",
                extra={"hour": hour.isoformat(), "kind": type(error).__name__, "reason": str(error)},
            )
            report.failed.append(hour)
            failed_in_a_row += 1
            if failed_in_a_row == MAX_FAILED_IN_A_ROW:
                report.left, report.stopped = len(pending) - number - 1, "repeated failures"
                break
            continue
        failed_in_a_row = 0
        entry = entry_for(rows, source=source.name, host=source.host, at=datetime.now(UTC))
        store.write_hour(tables, entry)
        report.collected.append(hour)
        seconds = clock() - started - spent
        slowest = max(slowest, seconds)
        log.info(
            "hour stored",
            extra={
                "hour": hour.isoformat(),
                "events": rows.events,
                "seconds": round(seconds, 1),
                **rows.counts,
            },
        )
    return report
