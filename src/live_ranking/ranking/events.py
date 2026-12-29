"""Turns stored hours into posts, likes and reposts, and these into what the feature engines read.

``load`` creates three tables, with numbers in place of account ids and keys:

* ``posts``: post, author, languages, reply, unsafe
* ``likes`` and ``reposts``: reader, post, author

Each row stands from ``since_us`` until ``until_us``. A post stands until it is deleted, a like until it is
undone. An account that is deactivated or deleted takes its rows with it. They stay away if it returns.

The view ``events`` has one event for the beginning of each row, and one with the sign -1 for the end of a
like or repost.
"""

from datetime import datetime
from hashlib import md5
from pathlib import Path
from typing import Any, Final

import duckdb
import pyarrow as pa

from live_ranking.features.definitions import Definitions
from live_ranking.feed.popular import LANGUAGES, UNSAFE
from live_ranking.ranking.protocol import LOOK_BACK_US, check_open
from live_ranking.storage.store import HOUR, Store

DEFINITIONS: Final = Definitions.load(Path(__file__).with_name("features.toml"))
# The counters that a case can use. A longer window would hold less on the first days of the sample.
COUNTERS: Final = Definitions(
    tuple(each for each in DEFINITIONS.features if each.step_us * each.steps <= LOOK_BACK_US)
)
NEVER: Final = 2**63 - 1

REACTIONS: Final = {"likes": "like", "reposts": "repost"}
POST_COLUMNS: Final = ("did", "rkey", "seen_at", "langs", "reply_parent", "labels")
REACTION_COLUMNS: Final = ("did", "rkey", "seen_at", "subject_did", "subject_rkey")
# Half of an MD5 sum is the same number everywhere, so every run draws the same readers.
_NUMBER: Final = "md5_number_lower({})"
ACCOUNT: Final = _NUMBER.format("did")
RECORD: Final = _NUMBER.format("did || '/' || rkey")

_SETUP: Final = f"""
CREATE OR REPLACE TABLE posts (
    post UBIGINT, author UBIGINT, languages VARCHAR[], reply BOOLEAN, unsafe BOOLEAN,
    since_us BIGINT, until_us BIGINT
);
CREATE OR REPLACE TABLE likes (
    reader UBIGINT, post UBIGINT, author UBIGINT, since_us BIGINT, until_us BIGINT
);
CREATE OR REPLACE TABLE reposts AS FROM likes;
CREATE OR REPLACE TEMP TABLE _deleted AS
SELECT collection, {RECORD} AS record, epoch_us(seen_at) AS time_us FROM deletes;
CREATE OR REPLACE TEMP TABLE _left AS
SELECT {ACCOUNT} AS account, epoch_us(seen_at) AS time_us
FROM account_events WHERE event = 'status' AND NOT active
"""
_ADD: Final = f"""
INSERT INTO {{table}}
SELECT r.* EXCLUDE (record, account), coalesce(least(d.time_us, a.time_us), {NEVER})
FROM ({{rows}}) r
ASOF LEFT JOIN (SELECT record, time_us FROM _deleted WHERE collection = '{{kind}}') d
    ON d.record = r.record AND d.time_us >= r.since_us
ASOF LEFT JOIN _left a ON a.account = r.account AND a.time_us >= r.since_us
ORDER BY r.since_us
"""
# Rows of the table ``stored``. A post without a language has the language ''.
POST_ROWS: Final = f"""
SELECT {RECORD} AS record, {ACCOUNT} AS account, did || '/' || rkey AS name, record AS post,
    account AS author, if(len(langs) = 0, [''], {LANGUAGES.format("langs")}) AS languages,
    reply_parent IS NOT NULL AS reply, list_has_any(labels, {list(UNSAFE)}) AS unsafe,
    epoch_us(seen_at) AS since_us
FROM stored
"""
# Likes of oneself say nothing about a post.
REACTION_ROWS: Final = f"""
SELECT {RECORD} AS record, {ACCOUNT} AS account, account AS reader,
    {_NUMBER.format("subject_did || '/' || subject_rkey")} AS post, {_NUMBER.format("subject_did")} AS author,
    epoch_us(seen_at) AS since_us
FROM stored WHERE did <> subject_did
"""
# A repo resync sends records again, so the first sighting of a post counts. If the archive has only a later
# version of a post, this is the moment of the edit.
_FIRST_SIGHTINGS: Final = """
DELETE FROM posts WHERE rowid IN (
    SELECT rowid FROM posts SEMI JOIN (SELECT post FROM posts GROUP BY post HAVING count(*) > 1) USING (post)
    QUALIFY row_number() OVER (PARTITION BY post ORDER BY since_us) > 1
)
"""
# A reader likes a post as long as one of the reader's likes stands. Likes that overlap become one.
_JOINED: Final = """
CREATE OR REPLACE TEMP TABLE _repeated AS
SELECT * FROM {table}
SEMI JOIN (SELECT reader, post FROM {table} GROUP BY reader, post HAVING count(*) > 1) USING (reader, post);
DELETE FROM {table} t USING _repeated r WHERE t.reader = r.reader AND t.post = r.post;
INSERT INTO {table}
SELECT reader, post, any_value(author), min(since_us), max(until_us) FROM (
    SELECT *, count(*) FILTER (apart) OVER (PARTITION BY reader, post ORDER BY since_us) AS part FROM (
        SELECT *, coalesce(since_us > max(until_us) OVER (
            PARTITION BY reader, post ORDER BY since_us ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
        ), true) AS apart FROM _repeated
    )
) GROUP BY reader, post, part
"""
_BEGIN_AND_END: Final = f"""
SELECT '{{event}}' AS event, since_us AS time_us, since_us AS counted_us, 1 AS sign, post, author, reader
FROM {{table}}
UNION ALL
SELECT '{{event}}', until_us, since_us, -1, post, author, reader FROM {{table}} WHERE until_us < {NEVER}
"""
_EVENTS: Final = f"""
CREATE OR REPLACE VIEW events AS
{_BEGIN_AND_END.format(event="like", table="likes")} UNION ALL
{_BEGIN_AND_END.format(event="repost", table="reposts")} UNION ALL
SELECT 'post', since_us, since_us, 1, post, author, NULL FROM posts
"""
_REQUESTS: Final = """
CREATE OR REPLACE TABLE requests AS
SELECT row_number() OVER (ORDER BY since_us, post, reader) AS id, since_us AS time_us, post, author, reader
FROM likes
"""


def number(name: str) -> int:
    """Return the number that stands for an account, or for a post named "account/key"."""
    return int.from_bytes(md5(name.encode(), usedforsecurity=False).digest()[8:], "little")


def load(
    con: duckdb.DuckDBPyConnection, store: Store, start: datetime, end: datetime, *, sealed: bool = True
) -> None:
    """Create ``posts``, ``likes``, ``reposts`` and ``events`` from the hours in [start, end), hour by hour.

    The purge removes undone likes and deleted posts from storage. They are therefore also missing for the
    time before they were undone or deleted, although a live counter had them then.

    Raises if these hours belong to the test day. Only the final test may say that it is not ``sealed``.
    """
    if sealed:
        check_open(start, end)
    for name in ("deletes", "account_events"):
        con.register(name, store.stored(name, start, end))
    run(con, _SETUP)
    nameless = f"SELECT * EXCLUDE (name) FROM ({POST_ROWS})"
    for source, table, kind, rows, columns in (
        ("posts", "posts", "post", nameless, POST_COLUMNS),
        ("post_edits", "posts", "post", nameless, POST_COLUMNS),
        *((table, table, kind, REACTION_ROWS, REACTION_COLUMNS) for table, kind in REACTIONS.items()),
    ):
        stored = store.snapshot(source, start, end)
        for number in range(int((end - start) / HOUR)):
            hour = start + HOUR * number
            con.register("stored", stored.scan(hour, hour + HOUR, columns).read_all())
            run(con, _ADD.format(table=table, rows=rows, kind=kind))
    run(con, _FIRST_SIGHTINGS)
    for table in REACTIONS:
        run(con, _JOINED.format(table=table))
    run(con, _EVENTS)
    for name in ("deletes", "account_events", "stored"):
        con.unregister(name)


def prepare(con: duckdb.DuckDBPyConnection, store: Store, start: datetime, end: datetime) -> None:
    """Load the hours in [start, end), and create ``requests``.

    Readers see a post shortly before they like it, so every like stands for one request.
    """
    load(con, store, start, end)
    run(con, _REQUESTS)


def table(con: duckdb.DuckDBPyConnection, query: str) -> pa.Table:
    """Return the answer to a query with the types that it has in the database."""
    return con.sql(query).to_arrow_table()


def run(con: duckdb.DuckDBPyConnection, statement: str, values: dict[str, Any] | None = None) -> None:
    # Without fetching the answer, DuckDB would run the statement only when the next one starts.
    con.execute(statement, values).fetchall()
