"""Do counters that are updated in seconds rank better than hourly ones?

Three rankers of the same kind learn from the same cases, and each from what it would know live:

* HOURLY knows what an hourly job had stored.
* COUNTERS orders the same posts, with the same scores of the methods, but its counters are fresh.
* EVERYTHING also looks up shared likes and known authors freshly. So it knows posts that are too new for an
  hourly job.

Fresh means one minute before the case. The Flink job computes the counters. It gets each event and request up
to a minute later than its time, in a random order.
"""

import tempfile
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa

from live_ranking.features import stream
from live_ranking.features.definitions import Definitions
from live_ranking.learning.kinds import Kind, Model
from live_ranking.learning.measures import by_people, gained, ratio, with_interval
from live_ranking.ranking import methods
from live_ranking.ranking.events import COUNTERS, run, table
from live_ranking.ranking.methods import Method
from live_ranking.ranking.protocol import FOUND_AMONG, HOUR_US, LOOK_BACK_US, SEEN_FIRST
from live_ranking.ranking.ranker import (
    COUNTER_NAMES,
    Candidates,
    add_to_lists,
    hourly_rows,
    rows,
    with_facts,
)

HOURLY: Final = "hourly"
COUNTERS_FRESH: Final = "fresh counters"
EVERYTHING: Final = "everything fresh"
SIDES: Final = (HOURLY, COUNTERS_FRESH, EVERYTHING)
# Hours since a liked post was written.
AGES: Final = (("up to 1 hour", 0, 1), ("1 to 6 hours", 1, 6), ("6 to 24 hours", 6, 24))
# The job answers for this long before the case, because an event may come that late.
LATE_US: Final = 60_000_000
FRESH: Final = f"time_us - {LATE_US}"

# Counters of posts and authors are asked for every candidate, those of readers only where they are not zero.
_OF_POSTS: Final = Definitions(tuple(each for each in COUNTERS.features if "reader" not in each.per))
_OF_READERS: Final = Definitions(tuple(each for each in COUNTERS.features if "reader" in each.per))
_ASK_FOR_POSTS: Final = f"""
CREATE OR REPLACE TABLE _asked_posts AS
SELECT row_number() OVER (ORDER BY case_id, post) AS id, case_id, post, author, {FRESH} AS time_us
FROM (SELECT case_id, post, author FROM hourly UNION SELECT case_id, post, author FROM fresh)
JOIN cases c ON c.id = case_id
"""
# The author 0 stands for no author, so that a reader without a like is asked for as well.
_ASK_FOR_READERS: Final = f"""
CREATE OR REPLACE TABLE _asked_readers AS
SELECT row_number() OVER (ORDER BY case_id, author) AS id, * FROM (
    SELECT DISTINCT c.id AS case_id, l.author, c.reader, c.{FRESH} AS time_us
    FROM cases c JOIN likes l USING (reader)
    WHERE l.since_us < c.time_us AND l.since_us >= c.time_us - {LOOK_BACK_US + 2 * HOUR_US}
    UNION ALL SELECT id, 0, reader, {FRESH} FROM cases
)
"""
_CASES_AT_ONCE: Final = 2000
_NAMES_OF_POSTS: Final = ", ".join(each.name for each in _OF_POSTS.features)
_OF_PAIRS: Final = tuple(each.name for each in _OF_READERS.features if "author" in each.per)
_OF_ALL: Final = tuple(each.name for each in _OF_READERS.features if "author" not in each.per)
_FRESH_COUNTERS: Final = f"""
CREATE OR REPLACE TABLE fresh_counters AS
SELECT p.case_id, p.post, {_NAMES_OF_POSTS}, {", ".join(f"r.{name}" for name in _OF_ALL)},
    {", ".join(f"coalesce(b.{name}, 0) AS {name}" for name in _OF_PAIRS)}
FROM _asked_posts p JOIN _of_posts USING (id)
JOIN (SELECT * FROM _asked_readers JOIN _of_readers USING (id) WHERE author = 0) r ON r.case_id = p.case_id
LEFT JOIN (SELECT * FROM _asked_readers JOIN _of_readers USING (id)) b
    ON b.case_id = p.case_id AND b.author = p.author
"""


def collect(
    con: duckdb.DuckDBPyConnection, sources: Mapping[str, Method], *, others: int | None = None
) -> int:
    """Create ``hourly`` and ``fresh`` with the candidates of all cases, and ``fresh_counters`` for them.

    ``hourly`` also has the hourly counters. Returns how many lines came too late for the job.
    """
    candidates = Candidates(sources, others=others)
    for number, told in enumerate(hourly_rows(con, candidates)):
        con.register("_told", told)
        _keep(con, "hourly", "_told", first=number == 0)
        con.unregister("_told")
    first = True
    for hour, batches in methods.batches(con, FRESH):
        methods.prepare_hour(con, hour)
        candidates.prepare(con, hour)
        for _ in batches:
            candidates.find(con)
            _keep(con, "fresh", "_candidates", first=first)
            first = False
    run(con, _ASK_FOR_POSTS)
    run(con, _ASK_FOR_READERS)
    late = _stream(con, _OF_POSTS, "_asked_posts", "_of_posts")
    late += _stream(con, _OF_READERS, "_asked_readers", "_of_readers")
    run(con, _FRESH_COUNTERS)
    return late


def _keep(con: duckdb.DuckDBPyConnection, name: str, source: str, *, first: bool) -> None:
    run(con, f"{f'CREATE OR REPLACE TABLE {name} AS' if first else f'INSERT INTO {name}'} FROM {source}")


def _stream(con: duckdb.DuckDBPyConnection, definitions: Definitions, asked: str, into: str) -> int:
    """Send the events that may count for the requests through the job. Its files are removed afterwards."""
    (first, last), *_ = con.execute(f"SELECT min(time_us), max(time_us) FROM {asked}").fetchall()
    window = f"time_us >= {first - LOOK_BACK_US - 2 * HOUR_US} AND time_us <= {last}"
    run(con, f"CREATE OR REPLACE TEMP VIEW _replayed AS FROM events WHERE {window}")
    with tempfile.TemporaryDirectory() as folder:
        job = stream.Job(Path(folder), memory="4g", packed=True)
        return stream.compute(
            con, definitions, job, events="_replayed", requests=asked, into=into, shuffle_ms=LATE_US // 1000
        )


def told(con: duckdb.DuckDBPyConnection, side: str, cases: str = "true") -> pa.Table:
    """Return what one side knows about its candidates, for the cases that a condition names."""
    names = ", ".join(COUNTER_NAMES)
    if side == HOURLY:
        return table(con, f"FROM hourly WHERE {cases} ORDER BY case_id, post")
    candidates = f"(SELECT * EXCLUDE ({names}) FROM hourly)" if side == COUNTERS_FRESH else "fresh"
    some = f"(SELECT * FROM {candidates} WHERE {cases})"
    return rows(con, some, f"SELECT case_id, post, {names} FROM fresh_counters WHERE {cases}")


def learn(con: duckdb.DuckDBPyConnection, kind: Kind, settings: Any) -> dict[str, Model]:
    """Let one ranker for each side learn from its own numbers."""
    models = {}
    for side in SIDES:
        known = told(con, side)
        happened, weight = known["happened"].to_numpy(), known["weight"].to_numpy()
        models[side] = kind.learn(with_facts(known), happened, weight, settings)
    return models


def rank(
    con: duckdb.DuckDBPyConnection,
    sources: Mapping[str, Method],
    models: Mapping[str, Model],
    *,
    parts: int = 3,
) -> int:
    """Create ``lists`` with the places of the right answers in the order of each side.

    The day is done in some parts, because the candidates of all cases would need much memory and space.
    Returns how many lines came too late for the job.
    """
    run(con, methods.NO_LISTS)
    run(con, "CREATE OR REPLACE TABLE _all_cases AS FROM cases")
    ((first, last),) = con.execute("SELECT min(stored_us), max(stored_us) + 1 FROM _all_cases").fetchall()
    late, length = 0, (last - first) // parts + 1
    for start in range(first, last, length):
        some = f"stored_us >= {start} AND stored_us < {start + length}"
        run(con, f"CREATE OR REPLACE TABLE cases AS FROM _all_cases WHERE {some}")
        late += collect(con, sources)
        ((first_case, last_case),) = con.execute("SELECT min(id), max(id) FROM cases").fetchall()
        for side, model in models.items():
            for case in range(first_case, last_case + 1, _CASES_AT_ONCE):
                some = told(con, side, f"case_id BETWEEN {case} AND {case + _CASES_AT_ONCE - 1}")
                add_to_lists(con, side, with_facts(some), model)
    run(con, "CREATE OR REPLACE TABLE cases AS FROM _all_cases")
    return late


def by_age(con: duckdb.DuckDBPyConnection, sides: Sequence[str]) -> dict[str, Any]:
    """Return the share of the right answers that each side has early, for posts of different ages."""
    found: dict[str, Any] = {}
    for name, youngest, oldest in AGES:
        age = "(c.time_us - p.since_us) / 3.6e9"
        places = ", ".join(
            f"max(l.place) FILTER (l.method = '{side}') AS place{number}" for number, side in enumerate(sides)
        )
        answers = con.execute(f"""SELECT any_value(c.people) AS people, {places}
            FROM answers a JOIN cases c ON c.id = a.case_id JOIN posts p ON p.post = a.post
            LEFT JOIN lists l ON l.case_id = a.case_id AND l.post = a.post
            WHERE {age} > {youngest} AND {age} <= {oldest} GROUP BY a.case_id, a.post""").fetchnumpy()
        place = [
            np.ma.filled(answers[f"place{number}"].astype(float), np.inf) for number in range(len(sides))
        ]
        found[name] = {"right_answers": len(answers["people"])}
        if not len(answers["people"]):
            continue
        for first in (SEEN_FIRST, FOUND_AMONG):
            early = [np.asarray(each <= first, np.float64) for each in place]
            sums = by_people(answers["people"], *early, np.ones(len(answers["people"])))
            found[name][f"share_among_the_first_{first}"] = {
                side: with_interval(sums, partial(ratio, part=number, whole=-1))
                | ({"more": with_interval(sums, partial(gained, simpler=0, other=number))} if number else {})
                for number, side in enumerate(sides)
            }
    return found
