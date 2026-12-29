"""Reads stored hours as the news that a live stream would have brought."""

from collections.abc import Iterator
from datetime import datetime

import duckdb

from live_ranking.events import to_us
from live_ranking.live.news import COLUMNS, News, read
from live_ranking.live.state import State
from live_ranking.storage.store import HOUR, Store


def replay(store: Store, start: datetime, end: datetime) -> Iterator[News]:
    """Yield the news of each hour in [start, end)."""
    stored = {name: store.snapshot(name, start, end) for name in COLUMNS}
    with duckdb.connect(config={"threads": 2}) as con:
        while start < end:
            tables = {
                name: stored[name].scan(start, start + HOUR, columns).read_all()
                for name, columns in COLUMNS.items()
            }
            yield read(con, tables, to_us(start), to_us(start + HOUR))
            start += HOUR


class Stream:
    """Feeds a state with stored hours, up to any moment. Hours that the state knows are passed over."""

    def __init__(self, state: State, hours: Iterator[News]) -> None:
        self.state = state
        self._hours = hours
        self._hour = next(hours)

    def until(self, before_us: int) -> None:
        """Let the state know everything that happened before a moment."""
        while max(self.state.known_us, self._hour.from_us) < before_us:
            while self._hour.before_us <= self.state.known_us:
                self._hour = next(self._hours)
            from_us = max(self.state.known_us, self._hour.from_us)
            self.state.take(self._hour.between(from_us, min(before_us, self._hour.before_us)))
