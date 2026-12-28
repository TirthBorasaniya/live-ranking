"""Cases and lists against the plain rules, and against a changed future."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import duckdb
import pytest

from live_ranking.events import LIKE, POST, Event, from_us, to_us
from live_ranking.features import batch
from live_ranking.feed import popular
from live_ranking.ranking import cases, methods, ranker
from live_ranking.ranking import events as stored_events
from live_ranking.ranking.methods import POPULAR, KnownAuthors, Method, SharedLikes
from live_ranking.ranking.towers import FoundByTowers
from live_ranking.storage.store import Store
from tests import plain_ranking as plain
from tests.helpers import account, delete, number, post, reaction
from tests.made_up_days import FIRST_DAY, HOUR_US, PEOPLE, made_up_days
from tests.made_up_models import AnyOrder, any_descriptions, any_towers
from tests.memory import MemoryStore

DAY = timedelta(days=1)
CASE_DAY = FIRST_DAY + 2 * DAY
SHARED = {
    "few people": SharedLikes(likes=3, likers=3, people=2, rare=0.5, busy=1.0, half_life_h=3),
    "two days": SharedLikes(look_back_h=48),
}
AUTHORS = {"known authors": KnownAuthors(loyal=0.7, fame=0.4, half_life_h=5)}
METHODS: Mapping[str, Method] = {**SHARED, **AUTHORS}


def load(events: list[Event], *, days: int = 3) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"threads": 1})
    end = CASE_DAY + DAY
    stored_events.load(con, cast(Store, MemoryStore(events)), end - days * DAY, end)
    return con


def lists(con: duckdb.DuckDBPyConnection, method: str) -> dict[int, list[tuple[int, float]]]:
    rows = "SELECT case_id, post, score FROM lists WHERE method = ? ORDER BY case_id, place"
    found: dict[int, list[tuple[int, float]]] = {}
    for case, *listed in con.execute(rows, [method]).fetchall():
        found.setdefault(case, []).append((listed[0], listed[1]))
    return found


@pytest.mark.parametrize("seed", range(6))
def test_cases_follow_the_rules(seed: int) -> None:
    events = made_up_days(seed)
    con = load(events)
    told = cases.draw(con, CASE_DAY, percent=100)
    expected = plain.cases(events, to_us(CASE_DAY))
    assert told["drawn"] == len(expected)
    assert told["drawn_without_earlier_likes"] == sum(not case.likes for case in expected)
    expected = [case for case in expected if case.answers]
    assert told["cases"] == len(expected) > 10
    rows = con.execute("SELECT id, reader, time_us, stored_us, likes, languages FROM cases ORDER BY id")
    for case, (case_id, *row) in zip(expected, rows.fetchall(), strict=True):
        stored = (case.time_us - 10 * 60_000_000) // HOUR_US * HOUR_US
        assert row == [
            number(case.reader), case.time_us, stored, len(case.likes), sorted(case.languages),
        ]  # fmt: skip
        answers = con.execute("SELECT post FROM answers WHERE case_id = ?", [case_id]).fetchall()
        assert {post for (post,) in answers} == {number(name) for name in case.answers}


@pytest.mark.parametrize("known", ["stored_us", "time_us - 60000000"])
@pytest.mark.parametrize("seed", range(3))
def test_lists_follow_the_rules(seed: int, known: str) -> None:
    events = made_up_days(seed)
    con = load(events)
    cases.draw(con, CASE_DAY, percent=100)
    methods.rank(con, METHODS, known=known, only_answers=False)
    expected = [case for case in plain.cases(events, to_us(CASE_DAY)) if case.answers]
    rows = con.execute(f"SELECT id, stored_us, {known} FROM cases ORDER BY id").fetchall()
    found = {name: lists(con, name) for name in (POPULAR, *METHODS)}
    longest: dict[str, int] = {}
    for case, (case_id, hour_us, known_us) in zip(expected, rows, strict=True):
        scored = plain.popular(events, case, hour_us)
        by_popularity = plain.in_order(scored)
        same(found[POPULAR].get(case_id, []), by_popularity, scored)
        for name, settings in SHARED.items():
            scores = plain.shared_likes(events, case, hour_us, known_us, settings)
            order = plain.filled_up(plain.in_order(scores), by_popularity)
            same(found[name].get(case_id, []), order, scored | scores)
            longest[name] = max(longest.get(name, 0), len(scores))
        for name, authors in AUTHORS.items():
            scores = plain.known_authors(events, case, hour_us, known_us, authors)
            order = plain.filled_up(plain.in_order(scores), by_popularity)
            same(found[name].get(case_id, []), order, scored | scores)
            longest[name] = max(longest.get(name, 0), len(scores))
    assert min(longest.values()) > 5


def test_a_list_ends_at_its_length() -> None:
    con = load(made_up_days(3))
    cases.draw(con, CASE_DAY, percent=100)
    methods.rank(con, SHARED, only_answers=False)
    whole = {name: lists(con, name) for name in (POPULAR, *SHARED)}
    methods.rank(con, SHARED, length=4, only_answers=False)
    for name, found in whole.items():
        assert max(map(len, found.values())) > 4
        assert lists(con, name) == {case: listed[:4] for case, listed in found.items()}


def test_only_the_places_of_right_answers_are_kept() -> None:
    con = load(made_up_days(3))
    cases.draw(con, CASE_DAY, percent=100)
    methods.rank(con, SHARED, only_answers=False)
    places = "SELECT * EXCLUDE (score) FROM lists SEMI JOIN answers USING (case_id, post) ORDER BY ALL"
    expected = con.execute(places).fetchall()
    methods.rank(con, SHARED)
    assert con.execute("SELECT * EXCLUDE (score) FROM lists ORDER BY ALL").fetchall() == expected != []


def same(found: list[tuple[int, float]], order: list[str], scores: dict[str, float]) -> None:
    assert [post for post, _ in found] == [number(name) for name in order]
    assert [score for _, score in found] == pytest.approx([scores[name] for name in order])


def futures(seed: int, events: list[Event], now_us: int) -> dict[str, list[Event]]:
    """Return the same past with other events from ``now_us`` on."""
    past = [event for event in events if event.seen_us < now_us]
    other = [event for event in made_up_days(seed + 100) if event.seen_us >= now_us]
    posts = sorted({(event.did, event.rkey) for event in past if event.collection == POST})
    worst: list[Event] = []

    def then(make: Any, *args: Any, **extra: Any) -> None:
        worst.append(make(0, now_us + len(worst) // 1000, *args, **extra))

    for place, (did, key) in enumerate(posts):
        for reader in PEOPLE:
            then(reaction, reader, f"later-{place}", (did, key))
        then(post, did, key, "text", langs=["nl"])
        then(delete, did, key)
    for did, key in {(event.did, event.rkey) for event in past if event.collection == LIKE}:
        then(delete, did, key, LIKE)
    for did in PEOPLE:
        then(account, did, "deleted")
    return {
        name: [replace(event, seq=place) for place, event in enumerate(past + rest, start=1)]
        for name, rest in {"nothing": [], "other days": other, "everything at once": worst}.items()
    }


def known_about(
    events: list[Event], moments: list[tuple[int, int, int]], *, days: int = 3
) -> duckdb.DuckDBPyConnection:
    con = load(events, days=days)
    con.execute("CREATE OR REPLACE TABLE moments (id BIGINT, reader UBIGINT, time_us BIGINT)")
    con.executemany("INSERT INTO moments VALUES (?, ?, ?)", moments)
    cases.look_back(con)
    return con


def everything_known(
    events: list[Event],
    moments: list[tuple[int, int, int]],
    *,
    days: int = 3,
    shared: Mapping[str, Method] = METHODS,
) -> dict[str, list[tuple[Any, ...]]]:
    """Return the cases of some readers and times, the posts that they offer, and the counters of these."""
    con = known_about(events, moments, days=days)
    methods.rank(con, shared, known="time_us", only_answers=False)
    con.execute("""CREATE TABLE requests AS
        SELECT row_number() OVER (ORDER BY case_id, post) AS id, time_us, post, author, reader
        FROM (SELECT DISTINCT case_id, post FROM lists)
        JOIN cases c ON c.id = case_id JOIN posts USING (post)""")
    batch.compute(con, stored_events.COUNTERS)
    tables = {"cases": "id", "liked": "case_id, post", "lists": "method, case_id, place", "features": "id"}
    return {
        name: list(map(rounded, con.execute(f"SELECT * FROM {name} ORDER BY {order}").fetchall()))
        for name, order in tables.items()
    }


def rounded(row: tuple[Any, ...]) -> tuple[Any, ...]:
    """The order in which numbers are added up changes the last digits of a sum."""
    return tuple(float(f"{value:.9g}") if isinstance(value, float) else value for value in row)


def moments(events: list[Event]) -> list[tuple[int, int, int]]:
    con = load(events)
    cases.draw(con, CASE_DAY, percent=100)
    return con.execute("SELECT * FROM moments ORDER BY id").fetchall()


@pytest.mark.parametrize("seed", range(4))
def test_nothing_from_the_moment_of_a_case_on_changes_what_is_known(seed: int) -> None:
    events = made_up_days(seed)
    drawn = moments(events)
    # The last case happens at the very moment at which everything changes.
    drawn = drawn[: len(drawn) // (seed + 1)]
    known = everything_known(events, drawn)
    assert min(map(len, known.values())) > 10
    for name, changed in futures(seed, events, drawn[-1][2]).items():
        assert everything_known(changed, drawn) == known, name


@pytest.mark.parametrize("seed", range(2))
def test_neither_towers_nor_ranker_know_what_comes_next(seed: int) -> None:
    events = made_up_days(seed)
    drawn = moments(events)[-25 * (seed + 1) :][:25]
    towers = FoundByTowers(any_towers(PEOPLE[:8]), any_descriptions(events + made_up_days(seed + 100)))
    sources: Mapping[str, Method] = {
        ranker.SHARED: SHARED["few people"], ranker.AUTHORS: KnownAuthors(), ranker.TOWERS: towers,
    }  # fmt: skip

    def told(changed: list[Event]) -> list[tuple[Any, ...]]:
        con = known_about(changed, drawn)
        methods.rank(con, {"towers": towers}, known="time_us", only_answers=False)
        for rows in ranker.hourly_rows(con, ranker.Candidates(sources)):
            ranker.add_to_lists(con, "ranker", ranker.with_facts(rows), AnyOrder(), only_answers=False)
        return list(map(rounded, con.execute("FROM lists ORDER BY method, case_id, place").fetchall()))

    known = told(events)
    assert {row[0] for row in known} == {POPULAR, "towers", "ranker"}
    for name, changed in futures(seed, events, drawn[-1][2]).items():
        assert told(changed) == known, name


@pytest.mark.parametrize("seed", range(3))
def test_one_day_of_history_is_enough(seed: int) -> None:
    """Everything known about the cases stays the same without the hours before the history day.

    Only a post of that time looks new if it is edited or sent again, and so does a like that is sent again.
    These repeats are left out here.
    """
    start = to_us(CASE_DAY - DAY)
    events = made_up_days(seed)
    before = {what(event) for event in events if event.seen_us < start}
    events = [event for event in events if event.seen_us < start or what(event) not in before]
    drawn = moments(events)
    assert drawn[0][2] < to_us(CASE_DAY) + 3 * HOUR_US
    kept = [event for event in events if event.seen_us >= start]
    assert len(kept) < len(events) - 100
    for name, settings in SHARED.items():
        with_one_day = everything_known(kept, drawn, days=2, shared={name: settings})
        with_two_days = everything_known(events, drawn, days=3, shared={name: settings})
        assert (with_one_day == with_two_days) == (settings.look_back_h == 24), name


def what(event: Event) -> object:
    """What a record is about: the liked post, or the post itself. Deletes and accounts repeat nothing."""
    if event.kind not in ("create", "update"):
        return event.seq
    record = event.record or {}
    return (event.did, record["subject"]["uri"] if event.collection == LIKE else event.rkey)


def test_the_popular_posts_are_those_of_the_feed() -> None:
    """Only repeats, edits and accounts that come back count differently there, so there are none here."""
    kept = [event for event in made_up_days(8) if event.kind in ("create", "delete")]
    first = {what(event): event for event in reversed(kept)}
    events = sorted(first.values(), key=lambda event: event.seq)
    con, store = load(events), cast(Store, MemoryStore(events))
    cases.draw(con, CASE_DAY, percent=100)
    methods.rank(con, {}, only_answers=False)
    found, feed = lists(con, POPULAR), {}
    drawn = [case for case in plain.cases(events, to_us(CASE_DAY)) if case.answers]
    rows = con.execute("SELECT id, stored_us FROM cases ORDER BY id").fetchall()
    for case, (case_id, stored_us) in zip(drawn, rows, strict=True):
        if stored_us not in feed:
            feed[stored_us] = popular.candidates(store, from_us(stored_us))
        listed = {f"{each.did}/{each.rkey}": each.score for each in feed[stored_us]}
        same(found.get(case_id, []), [name for name in listed if case.offers(name)], listed)
    assert max(map(len, found.values())) > 5
