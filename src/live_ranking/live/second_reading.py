"""Compares the state behind the live stream with what the collector stores for the same minutes.

The stream is followed for some minutes, first behind the present and then with it. The same minutes are then
read again, stored like an hour, and loaded by the SQL of ``ranking``. Every like, repost and post has to be
the same, with the same beginning and end.
"""

import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from typing import Any, Final

import duckdb
import pyarrow as pa

from live_ranking.events import Source, from_us
from live_ranking.jobs import entry_for
from live_ranking.live.following import SECOND_US, Follower
from live_ranking.live.news import Reacted, Wrote
from live_ranking.live.state import State
from live_ranking.ranking.events import NEVER, load
from live_ranking.rows import HourRows
from live_ranking.sources.live import HOSTS, LiveSource
from live_ranking.storage.store import HOUR, Store, floor_hour

# How far back to begin, and how long to follow the present.
MINUTES_BACK: Final = 4
SECONDS_LIVE: Final = 30
_REACTED: Final = "reader, post, author, since_us, until_us"
_ROWS: Final = {
    "likes": f"SELECT {_REACTED} FROM likes",
    "reposts": f"SELECT {_REACTED} FROM reposts",
    "posts": """SELECT post, author, array_to_string(list_sort(languages), ',') AS languages,
        reply OR unsafe AS hidden, since_us, until_us FROM posts""",
}


def compare(source: Callable[[], Source] = lambda: LiveSource(HOSTS[0])) -> dict[str, Any]:
    """Follow the stream, read it again, and count the rows that differ."""
    now_us = round(time.time() * SECOND_US)
    begin_us, until_us = now_us - MINUTES_BACK * 60 * SECOND_US, now_us + SECONDS_LIVE * SECOND_US
    with tempfile.TemporaryDirectory() as folder:
        state = State(known_us=begin_us)
        follower = Follower(state, source(), Path(folder, "copy"))
        thread = Thread(target=follower.run)
        thread.start()
        while state.known_us < until_us and thread.is_alive():
            time.sleep(0.1)
        follower.stop()
        thread.join()
        with Store.local(Path(folder, "store")) as store, duckdb.connect(config={"threads": 2}) as con:
            events = _collect(store, source(), begin_us, state.known_us)
            load(con, store, floor_hour(from_us(begin_us)), floor_hour(from_us(state.known_us)) + HOUR)
            return {
                "begins": from_us(begin_us).isoformat(),
                "minutes": (state.known_us - begin_us) / (60 * SECOND_US),
                "events": events,
                **{name: _compared(con, _ROWS[name], held) for name, held in _held(state).items()},
            }


def _collect(store: Store, source: Source, begin_us: int, before_us: int) -> int:
    """Read a part of the stream and store it. Returns the number of events."""
    hours: dict[datetime, HourRows] = {}
    for event in source.events(begin_us, before_us):
        hour = floor_hour(from_us(event.seen_us))
        if hour not in hours:
            hours[hour] = HourRows(hour)
        hours[hour].add(event)
    for rows in hours.values():
        entry = entry_for(rows, source=source.name, host=source.host, at=datetime.now(UTC))
        store.write_hour(rows.finish(), entry)
    return sum(rows.events for rows in hours.values())


def _held(state: State) -> dict[str, pa.Table]:
    """Return the rows of the state in the form of the tables."""
    found = {}
    for name, reactions in (("likes", state.likes), ("reposts", state.reposts)):
        rows = Reacted.joined([part.rows() for part in reactions.parts] or [Reacted.none()])
        found[name] = pa.table({column: getattr(rows, column) for column in _REACTED.split(", ")})
    posts = Wrote.joined([part.rows() for part in state.posts.parts])
    named = pa.array([",".join(sorted(each.split(","))) for each in state.languages.known])
    found["posts"] = pa.table(
        {
            "post": posts.post,
            "author": posts.author,
            "languages": named.take(pa.array(posts.languages)),
            "hidden": posts.hidden,
            "since_us": posts.since_us,
            "until_us": posts.until_us,
        }
    )
    return found


def _compared(con: duckdb.DuckDBPyConnection, rows: str, held: pa.Table) -> dict[str, int]:
    con.register("held", held)
    other = " UNION ALL ".join(
        f"({one} EXCEPT ALL {two})" for one, two in ((rows, "FROM held"), ("FROM held", rows))
    )
    ended = f"count(*) FILTER (until_us < {NEVER})"
    ((count, gone),) = con.execute(f"SELECT count(*), {ended} FROM ({rows})").fetchall()
    ((differ,),) = con.execute(f"SELECT count(*) FROM ({other})").fetchall()
    con.unregister("held")
    return {"rows": count, "undone_or_deleted": gone, "different": differ}
