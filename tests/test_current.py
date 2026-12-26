"""The query that applies deletes must agree with a plain replay of the same rules."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any, cast

import pyarrow as pa
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from live_ranking.events import LIKE, Event, from_us, to_us
from live_ranking.rows import ARROW_SCHEMAS
from live_ranking.storage.current import content, current, gather, judge, keys, last_keys
from live_ranking.storage.schema import RECORDS
from live_ranking.storage.store import HOUR, Store, floor_hour
from tests.helpers import START, account, delete, post, reaction, tid
from tests.histories import histories
from tests.memory import MemoryStore
from tests.model import Model

T = to_us(START)
DAY = 24 * 3_600_000_000


def view(
    events: Iterable[Event],
    name: str,
    start: datetime,
    end: datetime,
    through: datetime,
    *,
    purging: bool = False,
) -> dict[Any, Any]:
    """Return the rows that count, as readers see them or as the purge keeps them."""
    store = cast(Store, MemoryStore(events))
    if purging:
        due = [START + HOUR * n for n in range(80)]
        hours = [hour for hour in due if start <= hour < end]
        evidence = gather(
            store, hours, RECORDS, since=START, accounts_since=START, through=START + HOUR * 80, rewritten=due
        )
        stored, edits = store.snapshot(name, start, end), store.snapshot("post_edits", start, end)
        rows, before = keys(stored, start, end), last_keys(stored, start)
        kept = judge(name, rows, start, end, evidence, before=before, through=through)
        table = pa.concat_tables(
            [content(stored, hour, kept, edits if name == "posts" else None) for hour in hours]
        )
    else:
        table = current(store, name, start, end, through=through)
    found_rows = table.to_pylist()
    assert [row["seen_at"] for row in found_rows] == sorted(row["seen_at"] for row in found_rows)
    found = {
        (r["did"], r["rkey"]): (
            to_us(r["seen_at"]),
            r.get("text", ""),
            to_us(r["edited_at"]) if r.get("edited_at") else None,
        )
        for r in found_rows
    }
    assert len(found) == len(found_rows), "a record was returned twice"
    return found


@pytest.mark.parametrize(("name", "kind"), [("posts", "post"), ("likes", "like"), ("post_edits", None)])
@pytest.mark.parametrize("part", range(3))
@settings(max_examples=150, deadline=None)
@given(events=histories(), extra=st.integers(0, 40), cut=st.integers(1, 79), hide_inactive=st.booleans())
def test_agrees_with_a_plain_replay(
    part: int, name: str, kind: str | None, events: list[Event], extra: int, cut: int, hide_inactive: bool
) -> None:
    model = Model()
    for event in events:
        model.apply(event)
    last = floor_hour(from_us(events[-1].seen_us)) + HOUR if events else START + HOUR
    through, middle, end = last + HOUR * extra, START + HOUR * cut, START + HOUR * 80
    expected: dict[Any, Any] = (
        model.live(kind, to_us(through), hide_inactive=hide_inactive)
        if kind
        else model.live_edits(to_us(through), hide_inactive=hide_inactive)
    )
    assert view(events, name, START, end, through, purging=not hide_inactive) == expected
    # The purge keeps a repeat in a later period until the first row carries its evidence. Reads never do.
    if through >= end and hide_inactive:
        first = view(events, name, START, middle, through)
        second = view(events, name, middle, end, through)
        assert first | second == expected
        assert len(first) + len(second) == len(expected)


def read(events: list[Event], name: str = "posts", hours: int = 72) -> list[str]:
    through = START + HOUR * hours
    rows = current(cast(Store, MemoryStore(events)), name, START, START + HOUR, through=through).to_pylist()
    return [row.get("text", row["rkey"]) for row in rows]


def test_a_deleted_post_is_gone_and_the_others_stay() -> None:
    a, b = tid(T), tid(T + 1)
    events = [
        post(1, T, "did:a", a, "one"),
        post(2, T + 1, "did:a", b, "two"),
        post(3, T + 2, "did:b", a, "same key, other account"),
    ]
    assert read([*events, delete(4, T + 5 * DAY // 2, "did:a", a)]) == ["two", "same key, other account"]


@pytest.mark.parametrize("purging", [True, False])
@pytest.mark.parametrize(
    "key", ["self-made", "0000000000000", tid(T + 5 * DAY), tid(T - DAY // 2), "zzzzzzzzzzzzz", "a:b~c.d_e-f"]
)
def test_records_whose_key_says_nothing_about_their_time_are_deleted_too(key: str, purging: bool) -> None:
    """Other clients choose their own keys, and some computers have a wrong clock."""
    events = [
        post(1, T, "did:a", key, "gone"),
        post(2, T + 1, "did:b", key, "same key, other account"),
        post(3, T + 2, "did:a", tid(T + 2), "usual key"),
        reaction(4, T + 3, "did:c", key, ("did:b", key)),
        delete(5, T + 2 * DAY, "did:a", key),
        delete(6, T + 2 * DAY + 1, "did:c", key, LIKE),
    ]
    end, through = START + HOUR, START + 72 * HOUR
    posts = view(events, "posts", START, end, through, purging=purging)
    assert {text for _, text, _ in posts.values()} == {"same key, other account", "usual key"}
    assert view(events, "likes", START, end, through, purging=purging) == {}


def test_deleting_a_like_leaves_a_post_with_the_same_key() -> None:
    events = [
        post(1, T, "did:a", tid(T), "one"),
        reaction(2, T + 1, "did:a", tid(T), ("did:b", "k")),
        delete(3, T + 2, "did:a", tid(T), LIKE),
    ]
    assert read(events) == ["one"]
    assert read(events, "likes") == []


@pytest.mark.parametrize(
    ("status", "hidden"), [("deleted", True), ("takendown", True), ("deactivated", True), ("suspended", True)]
)
def test_inactive_accounts_are_hidden_and_only_final_ones_are_removed(status: str, hidden: bool) -> None:
    events = [post(1, T, "did:a", tid(T), "one"), account(2, T + 1, "did:a", status)]
    assert (read(events) == []) is hidden
    kept = view(events, "posts", START, START + HOUR, START + HOUR * 72, purging=True)
    assert bool(kept) is (status in ("deactivated", "suspended"))
    back = [*events, account(3, T + 2, "did:a", None, active=True)]
    assert (read(back) == ["one"]) is (status in ("deactivated", "suspended"))


def test_records_missing_from_a_resync_are_treated_as_deleted_once_it_has_settled() -> None:
    a, b, c = tid(T), tid(T + 1), tid(T + 2)
    first = [
        post(1, T, "did:a", a, "kept"),
        post(2, T + 1, "did:a", b, "deleted unseen"),
        post(3, T + 2, "did:b", c, "not involved"),
    ]
    early = [*first, Event(4, T + 100, "did:a", "sync"), post(5, T + 200, "did:a", a, "kept")]
    late = [*first, Event(4, T + 2 * DAY, "did:a", "sync"), post(5, T + 2 * DAY + 1, "did:a", a, "kept")]
    for events in (early, late):
        assert read(events, hours=24 * 4) == ["kept", "not involved"]
    assert read(late, hours=49) == ["kept", "deleted unseen", "not involved"]


def test_a_resync_that_spans_two_periods_does_not_count_a_record_twice() -> None:
    key, edge = tid(T), T + 3_600_000_000
    events = [
        post(1, T, "did:a", key, "one"),
        Event(2, edge - 1, "did:a", "sync"),
        post(3, edge + 1, "did:a", key, "one"),
    ]
    first, second = START + HOUR, START + 2 * HOUR
    for through in (second, START + 48 * HOUR):
        assert list(view(events, "posts", START, first, through)) == [("did:a", key)]
        assert view(events, "posts", first, second, through) == {}


def test_an_account_that_comes_back_gets_its_recent_records_back() -> None:
    key = tid(T)
    events = [
        post(1, T, "did:a", key, "one"),
        account(2, T + 10, "did:a", "takendown"),
        account(3, T + 20, "did:a", None, active=True),
        Event(4, T + 30, "did:a", "sync"),
        post(5, T + 40, "did:a", key, "one"),
    ]
    assert view(events, "posts", START, START + HOUR, START + 48 * HOUR) == {
        ("did:a", key): (T + 40, "one", None)
    }


def test_an_edit_shows_the_newest_text_at_the_original_time() -> None:
    key = tid(T)
    events = [
        post(1, T, "did:a", key, "first"),
        post(2, T + 10, "did:a", key, "second", kind="update"),
        post(3, T + DAY // 8, "did:a", key, "third", kind="update"),
    ]
    assert view(events, "posts", START, START + HOUR, START + HOUR * 5) == {
        ("did:a", key): (T, "third", T + DAY // 8)
    }
    edits = view(events, "post_edits", START, START + HOUR * 5, START + HOUR * 5)
    assert [text for _, text, _ in edits.values()] == ["third"]
    gone = [*events, delete(4, T + DAY // 6, "did:a", key)]
    assert view(gone, "posts", START, START + HOUR, START + HOUR * 5) == {}
    assert view(gone, "post_edits", START, START + HOUR * 5, START + HOUR * 5) == {}


def test_a_record_seen_by_two_hosts_at_a_boundary_counts_once() -> None:
    key, edge = tid(T), T + 3_600_000_000
    events = [post(1, edge - 5, "did:a", key, "one"), post(2, edge + 5, "did:a", key, "one")]
    later = START + HOUR
    assert view(events, "posts", START, later, later + HOUR) != {}
    assert view(events, "posts", later, later + HOUR, later + HOUR) == {}


def test_no_rows_at_all() -> None:
    empty = current(
        cast(Store, MemoryStore([])),
        "posts",
        START,
        START + timedelta(hours=1),
        through=START + timedelta(hours=1),
    )
    assert empty.num_rows == 0
    assert empty.schema == ARROW_SCHEMAS["posts"]
