"""Cases for a ranking: one reader at one moment, and what this reader liked next.

A case asks what to show a reader just before the first like in an hour. The right answers are the posts that
the reader likes from then on, for an hour. Everything else about a case was known before it.

``draw`` finds the cases of a day in the tables of ``events.load``. ``look_back`` describes any reader at any
moment. It does not read what comes later, so a live service could use it as well.
"""

from datetime import datetime
from typing import Any, Final

import duckdb

from live_ranking.events import to_us
from live_ranking.ranking.events import NEVER, run
from live_ranking.ranking.protocol import (
    CASE_HOURS,
    HOUR_US,
    LOOK_BACK_US,
    READERS_PERCENT,
    STORED_AFTER_US,
)

# Likes that were undone later neither open a case nor count as right answers.
_DRAWN: Final = f"""
CREATE OR REPLACE TABLE moments AS
SELECT row_number() OVER (ORDER BY time_us, reader) AS id, * FROM (
    SELECT reader, min(since_us) AS time_us FROM likes
    WHERE until_us = {NEVER} AND since_us >= $first AND since_us < $last AND reader // 1000 % 100 < $percent
    GROUP BY reader, since_us // {HOUR_US}
)
"""
_LIKED: Final = f"""
CREATE OR REPLACE TABLE liked AS
SELECT c.id AS case_id, l.post FROM moments c JOIN likes l USING (reader)
WHERE l.since_us < c.time_us AND l.until_us >= c.time_us AND l.since_us >= c.time_us - {LOOK_BACK_US}
"""
_CASES: Final = f"""
CREATE OR REPLACE TABLE cases AS
WITH known AS (
    SELECT c.id, count(*) AS likes, list_sort(list_distinct(flatten(list(p.languages)))) AS languages
    FROM moments c JOIN liked k ON k.case_id = c.id
    LEFT JOIN posts p
        ON p.post = k.post AND p.since_us < c.time_us AND p.since_us >= c.time_us - {LOOK_BACK_US}
    GROUP BY c.id
)
SELECT c.*, (c.time_us - {STORED_AFTER_US}) // {HOUR_US} * {HOUR_US} AS stored_us,
    (c.reader % 1000)::BIGINT AS people, coalesce(k.likes, 0) AS likes,
    if(k.languages IS NULL OR k.languages = [''], [], k.languages) AS languages
FROM moments c LEFT JOIN known k USING (id)
"""
# Why the post ``p`` is not offered in the case ``c``, or NULL if it is. ``k`` is a like before the case.
UNFIT: Final = f"""CASE
    WHEN p.post IS NULL OR p.since_us < c.time_us - {LOOK_BACK_US} THEN 'older than a day'
    WHEN p.since_us >= c.time_us THEN 'written later'
    WHEN p.until_us < c.time_us THEN 'deleted'
    WHEN p.reply THEN 'reply'
    WHEN p.unsafe THEN 'marked as unsafe'
    WHEN p.author = c.reader THEN 'own post'
    WHEN k.post IS NOT NULL THEN 'liked before'
    WHEN len(c.languages) > 0 AND NOT list_has_any(p.languages, c.languages) THEN 'new language'
END"""
_NEXT: Final = f"""
CREATE OR REPLACE TEMP TABLE _next AS
SELECT c.id AS case_id, l.post, {UNFIT} AS unfit
FROM cases c JOIN likes l USING (reader)
LEFT JOIN posts p ON p.post = l.post LEFT JOIN liked k ON k.case_id = c.id AND k.post = l.post
WHERE l.until_us = {NEVER} AND l.since_us >= c.time_us AND l.since_us < c.time_us + {HOUR_US}
"""


def draw(con: duckdb.DuckDBPyConnection, day: datetime, *, percent: int = READERS_PERCENT) -> dict[str, Any]:
    """Create the cases of a day, for some percent of the readers, and return what they consist of.

    ``answers`` gets the right answers with case_id and post. Cases without one cannot tell two lists apart,
    so they are left out.
    """
    start_us = to_us(day)
    values = {
        "first": start_us + CASE_HOURS.start * HOUR_US,
        "last": start_us + CASE_HOURS.stop * HOUR_US,
        "percent": percent,
    }
    run(con, _DRAWN, values)
    look_back(con)
    run(con, _NEXT)
    run(con, "CREATE OR REPLACE TABLE answers AS SELECT case_id, post FROM _next WHERE unfit IS NULL")
    drawn, without = con.execute("SELECT count(*), count(*) FILTER (likes = 0) FROM cases").fetchall()[0]
    run(con, "DELETE FROM cases WHERE id NOT IN (SELECT case_id FROM answers)")
    (kept, readers), *_ = con.execute("SELECT count(*), count(DISTINCT reader) FROM cases").fetchall()
    reasons = "SELECT coalesce(unfit, 'right answer'), count(*) FROM _next GROUP BY 1 ORDER BY 2 DESC, 1"
    return {
        "drawn": drawn,
        "drawn_without_earlier_likes": without,
        "cases": kept,
        "readers": readers,
        "likes_in_the_hour": dict(con.execute(reasons).fetchall()),
    }


def look_back(con: duckdb.DuckDBPyConnection) -> None:
    """Describe each reader in ``moments`` (id, reader, time_us) by what was known before that time.

    * ``liked``: case_id, post, for each post that the reader liked in the last day
    * ``cases``: id, reader, time_us, stored_us, people, likes, languages. ``stored_us`` is the end of the
      last hour that an hourly job would have stored by then. ``people`` is the group in which readers are
      drawn again for intervals. ``likes`` counts ``liked``, and ``languages`` are those of the liked posts.
      They are empty if no liked post names one.
    """
    run(con, _LIKED)
    run(con, _CASES)
