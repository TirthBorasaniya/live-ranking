from collections.abc import Mapping
from datetime import timedelta

from live_ranking.events import POST, Event, HourUnavailable, SourceBusy, SourceError, to_us
from live_ranking.jobs import LIVE_WINDOW, archive_hours, fill, live_hours
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, FakeSource, delete, post, tid, write

T = to_us(START)
H = 3_600_000_000


def source(hours: int, *, failing: Mapping[int, Exception] | None = None) -> FakeSource:
    events = [
        post(n + 1, T + n * H // 2, "did:a", tid(T + n * H // 2), f"text {n}") for n in range(2 * hours)
    ]
    return FakeSource(events, failing=failing)


def test_fills_missing_hours_and_nothing_else(store: Store) -> None:
    write(store, START + HOUR, [delete(1, T + H, "did:b", "k")])
    now = START + 3 * HOUR + timedelta(minutes=5)
    hours = [hour for hour in live_hours(store, now) if hour >= START]
    assert hours == [START, START + 2 * HOUR]
    report = fill(store, source(3), hours)
    assert report.collected == hours
    assert [entry.source for entry in store.ledger().values()] == ["fake", "test", "fake"]
    assert [hour for hour in live_hours(store, now) if hour >= START] == []


def test_the_live_window_ends_before_the_stream_forgets(store: Store) -> None:
    now = START + timedelta(minutes=30)
    hours = live_hours(store, now)
    assert hours == sorted(hours)
    assert hours[-1] == START - HOUR
    assert now - hours[0] <= LIVE_WINDOW < timedelta(hours=36)
    assert live_hours(store, START + timedelta(minutes=1))[-1] == START - 2 * HOUR


def test_the_archive_is_read_newest_day_first(store: Store) -> None:
    midnight = START.replace(hour=0)
    hours = archive_hours(store, midnight + LIVE_WINDOW + timedelta(hours=1, minutes=5), days=2)
    assert len(hours) == 48
    assert hours[:3] == [midnight, midnight + HOUR, midnight - timedelta(days=1)]
    assert hours[-1] == midnight - timedelta(days=1) - HOUR


def test_every_missing_hour_belongs_to_exactly_one_source(store: Store) -> None:
    now = START + timedelta(minutes=30)
    live, old = live_hours(store, now), archive_hours(store, now, days=3)
    assert not set(live) & set(old)
    assert max(old) + HOUR == min(live)


def test_a_busy_source_ends_the_run_without_blaming_the_hour(store: Store) -> None:
    hours = [START + HOUR * n for n in range(4)]
    report = fill(store, source(4, failing={T + 2 * H: SourceBusy("quota")}), hours)
    assert (report.collected, report.failed) == (hours[:2], [])
    assert (report.left, report.stopped) == (2, "source busy")


def test_an_unavailable_hour_does_not_block_the_next(store: Store) -> None:
    report = fill(store, source(2, failing={T: HourUnavailable("too old")}), [START, START + HOUR])
    assert (report.unavailable, report.collected) == ([START], [START + HOUR])
    assert list(store.ledger()) == [START + HOUR]


def test_hours_that_cannot_be_read_do_not_block_the_others(store: Store) -> None:
    hours = [START + HOUR * n for n in range(5)]
    broken = {T: SourceError("damaged"), T + 2 * H: SourceError("damaged")}
    report = fill(store, source(5, failing=broken), hours)
    assert (report.failed, report.collected) == (hours[0:3:2], [hours[1], *hours[3:]])
    assert (report.left, report.stopped) == (0, None)
    assert list(store.ledger()) == report.collected


def test_a_source_that_keeps_failing_ends_the_run(store: Store) -> None:
    hours = [START + HOUR * n for n in range(5)]
    down = source(5, failing={T + n * H: SourceError("down") for n in range(1, 5)})
    report = fill(store, down, hours)
    assert (report.collected, report.failed) == (hours[:1], hours[1:3])
    assert (report.left, report.stopped, len(down.asked)) == (2, "repeated failures", 3)


def test_an_hour_in_an_unknown_format_is_not_stored(store: Store) -> None:
    unreadable = [Event(n, T + n, "did:a", "create", POST, "k") for n in range(1, 150)]
    report = fill(store, FakeSource(unreadable), [START])
    assert (report.failed, store.ledger()) == ([START], {})


def test_a_silent_hour_is_treated_as_unavailable(store: Store) -> None:
    assert fill(store, FakeSource([]), [START]).unavailable == [START]
    assert store.ledger() == {}


def test_stops_before_the_time_budget_would_be_exceeded(store: Store) -> None:
    ticks = iter(range(0, 10_000, 100))
    report = fill(
        store,
        source(5),
        [START + HOUR * n for n in range(5)],
        budget=timedelta(seconds=650),
        clock=lambda: next(ticks),
    )
    assert report.stopped == "time budget"
    assert len(report.collected) + report.left == 5
    assert 1 <= len(report.collected) < 5
