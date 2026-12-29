"""What the live state holds, however the news arrive, and after a restart."""

import json
import random
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from live_ranking.events import LIKE, Event, to_us
from live_ranking.live import arrays, copies, parts
from live_ranking.live.news import Ends, Reacted
from live_ranking.live.replay import Stream, replay
from live_ranking.live.state import State
from live_ranking.ranking.events import NEVER
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, account, delete, number, post, reaction, tid
from tests.made_up_days import FIRST_DAY, HOUR_US, made_up_days, with_reposts
from tests.memory import MemoryStore
from tests.test_cases import CASE_DAY, DAY, load

T = to_us(START)
MINUTE = 60_000_000
POST = ("did:author", tid(T))
READER = "did:reader"


def stream(events: Iterable[Event], state: State) -> Stream:
    store = cast(Store, MemoryStore(events))
    hours = sorted(store.ledger())
    return Stream(state, replay(store, hours[0], hours[-1] + HOUR))


def reactions(state: State, kind: str) -> list[tuple[int, ...]]:
    found = [part.rows() for part in getattr(state, kind).parts]
    names = ("reader", "post", "author", "since_us", "until_us")
    return sorted(
        row for rows in found for row in zip(*(getattr(rows, n).tolist() for n in names), strict=True)
    )


def written(state: State) -> list[tuple[Any, ...]]:
    known = state.languages.known
    rows = [part.rows() for part in state.posts.parts]
    return sorted(
        (post, author, set(known[languages].split(",")), hidden, since, until)
        for each in rows
        for post, author, languages, hidden, since, until in zip(
            *(
                getattr(each, n).tolist()
                for n in ("post", "author", "languages", "hidden", "since_us", "until_us")
            ),
            strict=True,
        )
    )


@pytest.mark.parametrize("seed", range(8))
def test_the_state_holds_the_rows_of_the_sql(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """The news come in pieces of any length: some seconds, or many hours at once."""
    monkeypatch.setattr(parts, "SMALL", 30)
    events, draw = with_reposts(made_up_days(seed, events=1500)), random.Random(seed)
    con, state = load(events), State(hours=100)
    follow, now, end = stream(events, state), to_us(FIRST_DAY), to_us(CASE_DAY + DAY)
    while now < end:
        now = min(end, now + 1 + int(draw.expovariate(1) * draw.choice([MINUTE, HOUR_US, 12 * HOUR_US])))
        follow.until(now)
    for table in ("likes", "reposts"):
        rows = f"SELECT reader, post, author, since_us, until_us FROM {table}"
        assert reactions(state, table) == sorted(con.execute(rows).fetchall()), table
        assert len(reactions(state, table)) > 200
    rows = "SELECT post, author, languages, reply OR unsafe, since_us, until_us FROM posts"
    expected = [(p, a, set(languages), *rest) for p, a, languages, *rest in con.execute(rows).fetchall()]
    assert written(state) == sorted(expected, key=lambda row: row[0])
    hours = [part.begin_us for part in state.likes.parts]
    assert all(hours.count(hour) == 1 for hour in set(hours[:-2])), "an hour that is over is one part"


def like(minute: int, key: str) -> Event:
    return reaction(100 + minute, T + minute * MINUTE, READER, key, POST)


def undo(minute: int, key: str) -> Event:
    return delete(100 + minute, T + minute * MINUTE, READER, key, LIKE)


def periods(events: list[Event], *, step: int) -> list[tuple[int, int | None]]:
    """Return from which to which minute the reader likes the post. The news come every few minutes."""
    state = State()
    follow = stream([*events, account(999, T + 59 * MINUTE, "did:other", None, active=True)], state)
    for minute in range(step, 60 + step, step):
        follow.until(T + min(minute, 60) * MINUTE)
    rows = reactions(state, "likes")
    return [
        ((since - T) // MINUTE, None if until == NEVER else (until - T) // MINUTE)
        for *_, since, until in rows
    ]


@pytest.mark.parametrize("step", [1, 7, 60])
@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([like(1, "a"), like(3, "b")], [(1, None)]),
        ([like(1, "a"), like(3, "b"), undo(5, "a")], [(1, None)]),
        ([like(1, "a"), like(3, "b"), undo(5, "b")], [(1, None)]),
        ([like(1, "a"), like(3, "b"), undo(5, "a"), undo(8, "b")], [(1, 8)]),
        ([like(1, "a"), undo(5, "a"), like(9, "b")], [(1, 5), (9, None)]),
        ([like(1, "a"), undo(5, "a"), like(9, "a"), undo(12, "a")], [(1, 5), (9, 12)]),
        ([like(1, "a"), like(2, "b"), account(103, T + 3 * MINUTE, READER, "deleted")], [(1, 3)]),
        (
            [like(1, "a"), like(2, "b"), account(103, T + 3 * MINUTE, READER, "deactivated"),
             account(104, T + 4 * MINUTE, READER, None, active=True), like(9, "c"), undo(11, "a")],
            [(1, 3), (9, None)],
        ),
        ([undo(1, "a"), like(2, "a")], [(2, None)]),
    ],
)  # fmt: skip
def test_two_likes_of_a_reader_for_a_post_count_as_one(
    events: list[Event], expected: list[tuple[int, int | None]], step: int
) -> None:
    assert periods(events, step=step) == expected


def test_a_very_busy_reader_does_not_take_up_the_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Checking for repeated likes looks at every known like once, not once for each new one."""

    def liked(first: int, hour: int) -> Reacted:
        rows = np.arange(first, first + 3000)
        numbers, since_us = rows.astype(np.uint64), T + hour * HOUR_US + rows
        return Reacted(since_us, np.full(3000, NEVER), np.full(3000, 7, np.uint64), numbers, numbers, numbers)

    looked_at: list[int] = []
    spread = arrays.spread

    def counted(first: arrays.I64, last: arrays.I64) -> tuple[arrays.I64, arrays.I64]:
        looked_at.append(int((last - first).sum()))
        return spread(first, last)

    monkeypatch.setattr("live_ranking.live.reactions.spread", counted)
    nobody = np.empty(0, np.uint64)
    state, none = State(), Ends(nobody, nobody, np.empty(0, np.int64))
    state.likes.take(T, liked(0, 0), none, none)
    state.likes.take(T + HOUR_US, liked(2500, 1), none, none)
    assert sum(map(len, state.likes.parts)) == 5500, "500 of the new likes repeat known ones"
    assert max(looked_at) == 3000


def test_old_hours_are_dropped() -> None:
    state = State(hours=2)
    follow = stream([like(1, "a"), account(200, T + 200 * MINUTE, "did:other", None, active=True)], state)
    follow.until(T + 179 * MINUTE)
    assert len(reactions(state, "likes")) == 1
    follow.until(T + 181 * MINUTE)
    assert reactions(state, "likes") == []


def test_news_come_in_order_and_an_hour_ends_before_it_is_added_up() -> None:
    state = State()
    follow = stream([like(1, "a"), like(20, "b")], state)
    follow.until(T + 10 * MINUTE)
    with pytest.raises(ValueError, match="not over yet"):
        state.hourly(T + HOUR_US)
    with pytest.raises(ValueError, match="older than"):
        state.take(next(replay(cast(Store, MemoryStore([like(1, "a")])), START, START + HOUR)))


def test_a_post_that_is_not_hidden_has_a_name() -> None:
    state = State()
    key = tid(T + 5)
    shown = post(1, T + 5, "did:a", key, "text", langs=["en"])
    reply = post(
        2, T + 6, "did:a", "reply", "text", reply={"parent": {"uri": "at://x"}, "root": {"uri": "at://x"}}
    )
    follow = stream([shown, reply, post(3, T + 7, "did:web:a-longer-name.test", key, "text")], state)
    follow.until(T + HOUR_US)
    names = [f"did:a/{key}", f"did:web:a-longer-name.test/{key}"]
    assert state.posts.names(np.array([number(name) for name in names], np.uint64)) == names
    assert state.posts.about(np.array([number("did:a/reply")], np.uint64)).hidden.all()


@pytest.mark.parametrize("seed", range(3))
def test_a_restart_changes_nothing(seed: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The state that goes on from the last of some copies ends like the one that never stopped."""
    monkeypatch.setattr(parts, "SMALL", 30)
    events, draw = with_reposts(made_up_days(seed, events=1500)), random.Random(seed)
    hours = list(replay(cast(Store, MemoryStore(events)), FIRST_DAY, CASE_DAY + DAY))
    state, end = State(), to_us(CASE_DAY + DAY)
    follow = Stream(state, iter(hours))
    for now in sorted(draw.randrange(to_us(FIRST_DAY) + HOUR_US, end) for _ in range(5)):
        follow.until(now)
        copies.save(state, tmp_path / "copy")
        assert not list(tmp_path.rglob("*.new"))
    again = copies.load(tmp_path / "copy")
    assert again.known_us == state.known_us
    assert again.likes.several == state.likes.several
    for each in (follow, Stream(again, iter(hours))):
        each.until(end)
    for kind in ("likes", "reposts"):
        assert reactions(again, kind) == reactions(state, kind) != []
    assert written(again) == written(state) != []


def test_a_finished_hour_is_written_once_and_an_unfinished_copy_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, events = State(), made_up_days(5)
    follow, now = stream(events, state), to_us(FIRST_DAY) + 20 * HOUR_US
    follow.until(now)
    first = copies.save(state, tmp_path)
    files = {path.name: path.stat().st_mtime_ns for path in tmp_path.glob("likes-*.npz")}
    follow.until(now + HOUR_US // 2)
    assert copies.save(state, tmp_path) < first / 3
    kept = {
        path.name for path in tmp_path.glob("likes-*.npz") if files.get(path.name) == path.stat().st_mtime_ns
    }
    assert len(kept) >= len(files) - 1

    before = json.loads((tmp_path / copies.LIST).read_text())
    follow.until(now + HOUR_US)

    def full(*_: object) -> int:
        raise OSError("no space left")

    monkeypatch.setattr(copies, "_write", full)
    with pytest.raises(OSError, match="no space"):
        copies.save(state, tmp_path)
    assert json.loads((tmp_path / copies.LIST).read_text()) == before
    assert copies.load(tmp_path).known_us == now + HOUR_US // 2


NUMBERS = st.lists(st.integers(0, 30), max_size=40)


@given(NUMBERS, NUMBERS)
def test_numbers_are_found_and_grouped(some: list[int], wanted: list[int]) -> None:
    ordered = np.array(sorted(some), np.uint64)
    once, begins = arrays.groups(ordered)
    assert once.tolist() == sorted(set(some))
    assert np.diff(begins).tolist() == [some.count(each) for each in sorted(set(some))]
    place = arrays.find(once, np.array(wanted, np.uint64))
    assert [sorted(set(some))[at] if at >= 0 else None for at in place] == [
        each if each in some else None for each in wanted
    ]


@given(NUMBERS, st.integers(1, 10), st.randoms())
def test_the_best_come_first_and_equal_ones_by_number(
    some: list[int], count: int, draw: random.Random
) -> None:
    numbers = draw.sample(range(1000), len(some))
    order = arrays.best(np.array(some, float), np.array(numbers, np.uint64), count)
    expected = sorted(range(len(some)), key=lambda at: (-some[at], numbers[at]))[:count]
    assert order.tolist() == expected


@given(st.lists(st.tuples(st.lists(st.integers(0, 20), max_size=12), st.integers(0, 21)), max_size=8))
def test_stretches_are_cut_where_a_value_begins(rows: list[tuple[list[int], int]]) -> None:
    values = np.array([each for stretch, _ in rows for each in sorted(stretch)], np.uint32)
    last = np.cumsum([len(stretch) for stretch, _ in rows], dtype=np.int64)
    first = last - np.array([len(stretch) for stretch, _ in rows], np.int64)
    found = arrays.cut(values, first, last, np.array([at for _, at in rows], np.int64))
    assert (found - first).tolist() == [sum(each < at for each in stretch) for stretch, at in rows]
    which, whole = arrays.spread(first, last)
    assert whole.tolist() == list(range(len(values)))
    assert which.tolist() == [number for number, (stretch, _) in enumerate(rows) for _ in stretch]


@given(NUMBERS)
def test_rows_are_sorted_by_their_key(some: list[int]) -> None:
    once, first, rows, number = arrays.by_key(np.array(some, np.uint64))
    assert once.tolist() == sorted(set(some))
    assert once[number].tolist() == some
    assert rows.tolist() == sorted(range(len(some)), key=lambda row: some[row])
    assert np.diff(first).tolist() == [some.count(each) for each in sorted(set(some))]


def test_each_number_is_added_up_once() -> None:
    once, sums = arrays.add_up(np.array([7, 3, 7, 1], np.uint64), np.array([1.0, 2.0, 4.0, 8.0]))
    assert (once.tolist(), sums.tolist()) == ([1, 3, 7], [8.0, 2.0, 5.0])
    assert len(arrays.add_up(np.empty(0, np.uint64), np.empty(0))[0]) == 0
