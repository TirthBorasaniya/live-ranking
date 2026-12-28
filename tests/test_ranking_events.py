"""Stored likes, reposts and posts as events for the feature engines."""

from typing import Any, cast

import duckdb

from live_ranking.events import LIKE, REPOST, Event, to_us
from live_ranking.features import batch
from live_ranking.ranking.events import DEFINITIONS, prepare
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, account, delete, number, post, reaction, tid
from tests.memory import MemoryStore

T = to_us(START)
MINUTE = 60_000_000
POST = ("did:author", tid(T))
READER, OTHER = "did:reader", "did:other"
NAMES = {number(name): name for name in (READER, OTHER, "did:third")}


def like(minute: int, did: str, *, kind: str = LIKE) -> Event:
    return reaction(100 + minute, T + minute * MINUTE, did, f"{did[4:]}-{kind[-6:]}", POST, kind=kind)


def undo(minute: int, did: str, *, kind: str = LIKE) -> Event:
    return delete(100 + minute, T + minute * MINUTE, did, f"{did[4:]}-{kind[-6:]}", kind)


def load(*events: Event) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    prepare(con, cast(Store, MemoryStore(events)), START, START + 3 * HOUR)
    return con


def rows(con: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
    minute = f"((time_us - {T}) / {MINUTE})::INT, ((counted_us - {T}) / {MINUTE})::INT"
    found = con.execute(f"SELECT event, {minute}, sign, reader FROM events ORDER BY time_us").fetchall()
    return [(*row, NAMES[reader]) for *row, reader in found]


def test_an_undone_like_counts_backwards_from_then_on() -> None:
    con = load(like(1, READER), undo(5, READER), like(6, OTHER, kind=REPOST), undo(7, OTHER, kind=REPOST))
    assert rows(con) == [
        ("like", 1, 1, 1, READER),
        ("like", 5, 1, -1, READER),
        ("repost", 6, 6, 1, OTHER),
        ("repost", 7, 6, -1, OTHER),
    ]


def test_a_like_that_was_sent_again_counts_once() -> None:
    assert rows(load(like(1, READER), like(4, READER))) == [("like", 1, 1, 1, READER)]


def test_two_likes_of_one_reader_for_a_post_count_as_one_until_both_are_undone() -> None:
    second = reaction(103, T + 3 * MINUTE, READER, "second", POST)
    undone = delete(107, T + 7 * MINUTE, READER, "second", LIKE)
    assert rows(load(like(1, READER), second, undo(5, READER), undone, like(9, READER))) == [
        ("like", 1, 1, 1, READER),
        ("like", 7, 1, -1, READER),
        ("like", 9, 9, 1, READER),
    ]


def test_an_account_that_leaves_takes_its_likes_with_it() -> None:
    left = account(105, T + 5 * MINUTE, READER, "deactivated")
    back = account(106, T + 6 * MINUTE, READER, None, active=True)
    assert rows(load(like(1, READER), left, back)) == [
        ("like", 1, 1, 1, READER),
        ("like", 5, 1, -1, READER),
    ]


def test_a_like_of_oneself_does_not_count() -> None:
    assert rows(load(like(1, POST[0]))) == []


def test_every_like_asks_for_the_features_of_its_moment() -> None:
    con = load(
        post(1, T, *POST, "hello"),
        like(1, OTHER),
        like(2, OTHER, kind=REPOST),
        like(61, READER),
        undo(62, OTHER),
        like(70, "did:third"),
    )
    batch.compute(con, DEFINITIONS)
    con.execute("CREATE TABLE asked AS SELECT * FROM requests JOIN features USING (id)")
    columns = "post_likes_10m, post_likes_24h, post_waited_24h, post_reposts_24h, author_posts_24h"
    found = con.execute(f"SELECT reader, {columns}, reader_likes_24h FROM asked ORDER BY id").fetchall()
    assert [(NAMES[reader], *counted) for reader, *counted in found] == [
        (OTHER, 0, 0, None, 0, 1, 0),
        (READER, 0, 1, 3600.0, 1, 1, 0),
        ("did:third", 1, 1, 540.0, 1, 1, 0),
    ]
