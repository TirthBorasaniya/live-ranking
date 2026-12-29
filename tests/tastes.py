"""A made-up network in which it is known why people like posts."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, cast

import duckdb
import numpy as np
import pyarrow as pa
import pytest
from numpy.typing import NDArray

from live_ranking.events import Event, to_us
from live_ranking.ranking import cases, choose
from live_ranking.ranking.descriptions import SCALE, WIDTH, Descriptions
from live_ranking.ranking.events import _EVENTS, NEVER, run
from live_ranking.ranking.protocol import HISTORY_DAY, HOUR_US
from live_ranking.storage.store import Store
from tests.helpers import post, reaction
from tests.memory import MemoryStore

TASTES = 10


@dataclass(frozen=True)
class Tastes:
    """Posts and likes of some days. The number of a post or an author, modulo TASTES, is its subject.

    Every reader has a favourite subject, which is found in the same way. ``taste`` is the share of the likes
    that go to posts about it. The others go to any post. Posts are liked in their first hours, and some much
    more than others.
    """

    written: NDArray[np.int64]
    reader: NDArray[np.int64]
    liked: NDArray[np.int64]
    at: NDArray[np.int64]

    @classmethod
    def draw(
        cls, taste: float, *, days: int = 2, readers: int = 300, posts: int = 1500, likes: int = 15_000
    ) -> "Tastes":
        """Draw that many posts and likes for each day. Times are counted from the first day."""
        random, end = np.random.default_rng(1), days * 24 * HOUR_US
        written = np.sort(random.integers(0, end, days * posts))
        fame = random.pareto(1.5, len(written)) + 0.1
        reader = random.integers(0, readers, days * likes)
        at = np.sort(random.integers(HOUR_US, end, days * likes))
        liked = np.empty(len(at), np.int64)
        for number, by_taste in enumerate(random.random(len(at)) < taste):
            first, last = np.searchsorted(written, [at[number] - 6 * HOUR_US, at[number]])
            offered = np.arange(first, last)
            if by_taste:
                offered = offered[offered % TASTES == reader[number] % TASTES]
            liked[number] = random.choice(offered, p=fame[offered] / fame[offered].sum())
        return cls(written, reader, liked, at)

    def fill(self, con: duckdb.DuckDBPyConnection, first_day: datetime) -> None:
        """Create the tables and the view of ``events.load``. Nobody reposts anything."""
        start, author = to_us(first_day), "(100000 + post % 100)::UBIGINT AS author"
        con.register(
            "written", pa.table({"post": np.arange(len(self.written)), "time_us": start + self.written})
        )
        con.register(
            "given", pa.table({"reader": self.reader, "post": self.liked, "time_us": start + self.at})
        )
        con.execute(f"""
            CREATE OR REPLACE TABLE posts AS
            SELECT post::UBIGINT AS post, {author}, ['en'] AS languages,
                false AS reply, false AS unsafe, time_us AS since_us, {NEVER} AS until_us FROM written;
            CREATE OR REPLACE TABLE likes AS
            SELECT reader::UBIGINT AS reader, post::UBIGINT AS post, {author},
                min(time_us) AS since_us, {NEVER} AS until_us FROM given GROUP BY ALL;
            CREATE OR REPLACE TABLE reposts AS FROM likes LIMIT 0
        """).fetchall()
        run(con, _EVENTS)

    def events(self, first_day: datetime) -> list[Event]:
        """Return the same posts and likes as they come from the network."""
        start = to_us(first_day)
        posts = [
            (start + at, post, (0, start + at, f"did:author{number % 100}", f"p{number}", "text"))
            for number, at in enumerate(self.written.tolist())
        ]
        likes = [
            (start + at, reaction, (0, start + at, f"did:reader{who}", f"l{number}", posts[what][2][2:4]))
            for number, (who, what, at) in enumerate(
                zip(self.reader.tolist(), self.liked.tolist(), self.at.tolist(), strict=True)
            )
        ]
        happened: list[Any] = sorted([*posts, *likes], key=lambda each: each[0])
        return [replace(make(*of), seq=place) for place, (_, make, of) in enumerate(happened, start=1)]

    def describe(self) -> Descriptions:
        """Give each post a text about its subject, with some noise."""
        random, count = np.random.default_rng(2), len(self.written)
        subjects = random.normal(0, 0.1, (TASTES, WIDTH))
        text = subjects[np.arange(count) % TASTES] + random.normal(0, 0.05, (count, WIDTH))
        whole = np.clip(np.rint(text * SCALE), -127, 127).astype(np.int8)
        return Descriptions(np.arange(count, dtype=np.uint64), np.zeros(count, np.uint8), whole)


@contextmanager
def standing_in(
    tastes: Tastes, end: datetime, loads: list[tuple[datetime, datetime, bool]] | None = None
) -> Iterator[Store]:
    """Put made-up days from the history day to ``end`` in the place of the sample.

    Every reader is drawn, and cases begin in three hours only. ``loads`` gets the hours that are loaded, and
    whether the test day was sealed then.
    """

    def load(con: Any, store: Store, start: datetime, end: datetime, *, sealed: bool = True) -> None:
        if loads is not None:
            loads.append((start, end, sealed))
        tastes.fill(con, HISTORY_DAY)
        for table in ("posts", "likes"):
            con.execute(f"DELETE FROM {table} WHERE since_us NOT BETWEEN ? AND ?", [to_us(start), to_us(end)])

    def draw(con: Any, day: datetime, **_: int) -> dict[str, Any]:
        return cases_draw(con, day, percent=100)

    cases_draw = cases.draw
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(choose, "load", load)
        patch.setattr(cases, "draw", draw)
        patch.setattr(cases, "CASE_HOURS", range(12, 15))
        patch.setitem(choose._DATABASE, "threads", 1)
        yield cast(
            Store, MemoryStore([Event(1, to_us(day), "did:x", "account") for day in (HISTORY_DAY, end)])
        )
