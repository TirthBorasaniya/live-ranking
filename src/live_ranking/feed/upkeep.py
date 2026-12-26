"""Keeps the published list and the log of readers up to date with the collected hours."""

import logging
from datetime import datetime, timedelta
from typing import Any, Final

import duckdb

from live_ranking.feed import popular
from live_ranking.feed.check import PostCheck
from live_ranking.feed.history import History
from live_ranking.feed.lists import Entry, Lists, NoList, compose, publish
from live_ranking.storage.current import DUCKDB
from live_ranking.storage.store import Store, floor_hour

log = logging.getLogger(__name__)

# Two posts of one author are enough for one list.
PER_AUTHOR: Final = 2
# How far back deleted accounts are looked up. The job runs every day, so this covers a longer failure.
LOOK_BACK: Final = timedelta(days=10)


class NothingToShow(Exception):
    """There are no posts to list. The last good list stays in use."""


def refresh_list(store: Store, check: PostCheck) -> dict[str, Any]:
    """Publish a new list if an hour was collected since the current one was made. Returns counts."""
    as_of = popular.latest(store)
    if as_of is None:
        raise NothingToShow("no hour has been collected yet")
    try:
        current = Lists(store.objects).current()
        if current.as_of >= as_of and current.algorithm == popular.ALGORITHM:
            return {"as_of": as_of, "published": False}
    except NoList:
        pass
    found = popular.candidates(store, as_of)
    passed = check.passed(post.uri for post in found)
    entries = [Entry(post.uri, post.score, post.languages) for post in found if post.uri in passed]
    if not entries:
        raise NothingToShow("no post passed the check")
    ranked = compose(as_of, popular.ALGORITHM, entries, per_author=PER_AUTHOR)
    publish(store.objects, ranked)
    return {
        "as_of": as_of,
        "published": True,
        "candidates": len(found),
        "dropped": dict(check.dropped),
        "posts": len(ranked.entries),
    }


def forget_deleted_readers(store: Store, history: History, now: datetime) -> int:
    """Remove the reading history of accounts that were deleted or taken down. Returns how many had one."""
    end = floor_hour(now)
    con = duckdb.connect(config=DUCKDB)
    try:
        con.register("account_events", store.stored("account_events", end - LOOK_BACK, end))
        gone = con.execute(
            "SELECT DISTINCT did FROM account_events WHERE status IN ('deleted', 'takendown')"
        ).fetchall()
    finally:
        con.close()
    return history.forget(did for (did,) in gone)
