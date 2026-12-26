"""Turns stored likes, reposts and posts into the events and requests that the feature engines read."""

from datetime import datetime
from pathlib import Path
from typing import Final

import duckdb

from live_ranking.features.definitions import Definitions
from live_ranking.storage.store import Store

DEFINITIONS: Final = Definitions.load(Path(__file__).with_name("features.toml"))
_CREATE: Final = """
CREATE OR REPLACE TABLE events (
    event VARCHAR, time_us BIGINT, counted_us BIGINT, sign TINYINT,
    post VARCHAR, author VARCHAR, reader VARCHAR
)
"""
# A repo resync sends records again, so the first sighting counts. Likes of oneself say nothing about a post.
_REACTIONS: Final = """
INSERT INTO events
WITH given AS (
    SELECT did, rkey, min(seen_at) AS seen_at,
        arg_min(subject_did, seen_at) AS author, arg_min(subject_rkey, seen_at) AS subject
    FROM {table} GROUP BY did, rkey HAVING did <> author
), undone AS (
    SELECT did, rkey, min(d.seen_at) AS undone_at FROM deletes d JOIN given g USING (did, rkey)
    WHERE d.collection = '{event}' AND d.seen_at >= g.seen_at GROUP BY did, rkey
)
SELECT '{event}', epoch_us(seen_at), epoch_us(seen_at), 1, author || '/' || subject, author, did FROM given
UNION ALL
SELECT '{event}', epoch_us(undone_at), epoch_us(seen_at), -1, author || '/' || subject, author, did
FROM given JOIN undone USING (did, rkey)
"""
_POSTS: Final = """
INSERT INTO events
SELECT 'post', epoch_us(min(seen_at)), epoch_us(min(seen_at)), 1, did || '/' || rkey, did, NULL
FROM posts GROUP BY did, rkey
"""
_REQUESTS: Final = """
CREATE OR REPLACE TABLE requests AS
SELECT row_number() OVER (ORDER BY time_us, post, reader) AS id, time_us, post, author, reader
FROM events WHERE event = 'like' AND sign > 0
"""


def prepare(con: duckdb.DuckDBPyConnection, store: Store, start: datetime, end: datetime) -> None:
    """Create ``events`` and ``requests`` from the hours in [start, end).

    Readers see a post shortly before they like it, so every like stands for one request.

    The purge removes undone likes from storage. In hours that were purged, such a like is therefore also
    missing for the requests between the like and its undoing, although a live counter had it then.
    """
    con.execute(_CREATE)
    for name in ("likes", "reposts", "posts", "deletes"):
        con.register(name, store.stored(name, start, end))
    for table, event in (("likes", "like"), ("reposts", "repost")):
        con.execute(_REACTIONS.format(table=table, event=event)).fetchall()
    con.execute(_POSTS).fetchall()
    con.execute(_REQUESTS).fetchall()
    for name in ("likes", "reposts", "posts", "deletes"):
        con.unregister(name)
