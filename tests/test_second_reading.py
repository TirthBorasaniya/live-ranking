"""The comparison of the live state with a second reading of the stream has to notice every difference."""

import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from live_ranking.events import LIKE, REPOST, Event
from live_ranking.live import second_reading
from tests.helpers import account, delete, post, reaction, tid

SECOND_US = 1_000_000


class Stream:
    """Half a minute with two events in each second, and then an event now and then."""

    name, host = "made up", "test"
    begin_us = 0
    without = 0

    def __init__(self) -> None:
        Stream.begin_us = Stream.begin_us or time.time_ns() // 1000 - 40 * SECOND_US
        at, self.all = Stream.begin_us, list[Event]()
        for n in range(1, 60):
            when = at + n * SECOND_US // 2
            wrote = post(n, when, "did:a", tid(at + n), "text", langs=["pt-BR", "en"])
            likes = reaction(n, when, f"did:{n}", tid(when), ("did:a", tid(at + 1 + n // 10 * 10)))
            undoes = delete(n, when, f"did:{n - 4}", tid(when - 2 * SECOND_US), LIKE)
            self.all.append(wrote if n % 10 == 1 else undoes if n % 10 == 9 else likes)
        # Everybody who likes something later than the first half also reposts it.
        self.all += [
            replace(e, seq=e.seq + 100, collection=REPOST) for e in self.all[30:] if e.collection == LIKE
        ]
        self.all.sort(key=lambda e: (e.seen_us, e.seq))
        self.all = [replace(e, seq=n) for n, e in enumerate(self.all, start=1)]

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        yield from (e for e in self.all if start_us <= e.seen_us < end_us and e.seq != Stream.without)
        for seq in range(1000, 10**6):
            now = time.time_ns() // 1000
            if now >= end_us:
                return
            yield account(seq, now, "did:tick", None, active=True)
            time.sleep(0.05)


@pytest.fixture(autouse=True)
def short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(second_reading, "MINUTES_BACK", 1)
    monkeypatch.setattr(second_reading, "SECONDS_LIVE", 1)
    monkeypatch.setattr(Stream, "begin_us", 0)


def test_the_state_has_the_rows_of_the_tables() -> None:
    found = second_reading.compare(Stream)
    assert found["events"] >= 80
    assert found["minutes"] > 1
    assert found["likes"] == {"rows": 47, "undone_or_deleted": 6, "different": 0}
    assert found["posts"] == {"rows": 6, "undone_or_deleted": 0, "different": 0}
    assert (found["reposts"]["rows"], found["reposts"]["different"]) == (23, 0)


def test_a_missing_like_is_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    readings: list[Any] = []

    def source() -> Stream:
        readings.append(None)
        monkeypatch.setattr(Stream, "without", 0 if len(readings) == 1 else 5)
        return Stream()

    assert second_reading.compare(source)["likes"]["different"] == 1
