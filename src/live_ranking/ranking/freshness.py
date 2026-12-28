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
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa

from live_ranking.features import batch, parity, stream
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

# The job runs once each for the counters of posts, of authors and of readers. Together they would need more
# memory. A reader and an author without a like between them have 0, so only the other pairs are asked for.
# The author 0 stands for none, so that every reader is asked for.
_PAIRS: Final = "SELECT case_id, post, author FROM hourly UNION SELECT case_id, post, author FROM fresh"
_ASKED: Final[Mapping[str, str]] = {
    "post": f"SELECT DISTINCT case_id, post FROM ({_PAIRS})",
    "author": f"SELECT DISTINCT case_id, author FROM ({_PAIRS})",
    "reader": f"""SELECT DISTINCT c.id AS case_id, l.author, c.reader FROM cases c JOIN likes l USING (reader)
        WHERE l.since_us < c.time_us AND l.since_us >= c.time_us - {LOOK_BACK_US + 2 * HOUR_US}
        UNION ALL SELECT id, 0, reader FROM cases""",
}
_COUNTERS: Final = {
    kind: Definitions(tuple(each for each in COUNTERS.features if each.per[0] == kind)) for kind in _ASKED
}
_CASES_AT_ONCE: Final = 2000
# One of this many answers of the job is compared with SQL.
_COMPARED: Final = 50
_OF_PAIRS: Final = tuple(each.name for each in _COUNTERS["reader"].features if "author" in each.per)
_OF_ALL: Final = tuple(each.name for each in _COUNTERS["reader"].features if "author" not in each.per)
_FRESH_COUNTERS: Final = f"""
CREATE OR REPLACE TABLE fresh_counters AS
SELECT p.case_id, p.post, {", ".join(f"p.{each.name}" for each in _COUNTERS["post"].features)},
    {", ".join(f"a.{each.name}" for each in _COUNTERS["author"].features)},
    {", ".join(f"r.{name}" for name in _OF_ALL)},
    {", ".join(f"coalesce(b.{name}, 0) AS {name}" for name in _OF_PAIRS)}
FROM ({_PAIRS}) k JOIN _fresh_post p USING (case_id, post) JOIN _fresh_author a USING (case_id, author)
JOIN (FROM _fresh_reader WHERE author = 0) r ON r.case_id = k.case_id
LEFT JOIN _fresh_reader b ON b.case_id = k.case_id AND b.author = k.author
"""


@dataclass(frozen=True, slots=True)
class Replay:
    """How many lines came too late for the job, and how many of its values were compared with SQL."""

    late: int = 0
    compared: int = 0

    def __add__(self, other: "Replay") -> "Replay":
        return Replay(self.late + other.late, self.compared + other.compared)


def collect(
    con: duckdb.DuckDBPyConnection, sources: Mapping[str, Method], *, others: int | None = None
) -> Replay:
    """Create ``hourly`` and ``fresh`` with the candidates of all cases, and ``fresh_counters`` for them.

    ``hourly`` also has the hourly counters.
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
    told = [_stream(con, kind) for kind in _ASKED]
    run(con, _FRESH_COUNTERS)
    return Replay(sum(each.late for each in told), sum(each.compared for each in told))


def _keep(con: duckdb.DuckDBPyConnection, name: str, source: str, *, first: bool) -> None:
    run(con, f"{f'CREATE OR REPLACE TABLE {name} AS' if first else f'INSERT INTO {name}'} FROM {source}")


def _stream(con: duckdb.DuckDBPyConnection, kind: str) -> Replay:
    """Create a table with the counters of one kind that the job gives one minute before each case.

    It gets all events that may count. Its files are removed afterwards. Some of its answers are compared with
    those of the SQL engine. Raises if one differs.
    """
    key, definitions = "post" if kind == "post" else "author", _COUNTERS[kind]
    run(
        con,
        f"""CREATE OR REPLACE TABLE _requested AS
        SELECT row_number() OVER (ORDER BY k.case_id, k.{key}) AS id, k.*, c.{FRESH} AS time_us
        FROM ({_ASKED[kind]}) k JOIN cases c ON c.id = k.case_id""",
    )
    ((first, last),) = con.execute("SELECT min(time_us), max(time_us) FROM _requested").fetchall()
    window = f"time_us >= {first - LOOK_BACK_US - 2 * HOUR_US} AND time_us <= {last}"
    run(con, f"CREATE OR REPLACE TEMP VIEW _replayed AS FROM events WHERE {window}")
    with tempfile.TemporaryDirectory() as folder:
        late = stream.compute(
            con,
            definitions,
            stream.Job(Path(folder), memory="4g", packed=True),
            events="_replayed",
            requests="_requested",
            into="_answered",
            shuffle_ms=LATE_US // 1000,
        )
    run(con, f"CREATE OR REPLACE TABLE _some AS FROM _requested WHERE id % {_COMPARED} = 0")
    batch.compute(con, definitions, events="_replayed", requests="_some", into="_expected")
    run(con, "CREATE OR REPLACE TABLE _given AS FROM _answered SEMI JOIN _some USING (id)")
    found = parity.compare(con, definitions, "_expected", "_given")
    if found["different"]:
        raise parity.Unproven(f"the job counts differently than SQL: {found['different']}")
    run(con, f"CREATE OR REPLACE TABLE _fresh_{kind} AS FROM _requested JOIN _answered USING (id)")
    return Replay(late, found["values"])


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
) -> Replay:
    """Create ``lists`` with the places of the right answers in the order of each side.

    The day is done in some parts, because the candidates of all cases would need much memory and space.
    """
    run(con, methods.NO_LISTS)
    run(con, "CREATE OR REPLACE TABLE _all_cases AS FROM cases")
    ((first, last),) = con.execute("SELECT min(stored_us), max(stored_us) + 1 FROM _all_cases").fetchall()
    replay, length = Replay(), (last - first) // parts + 1
    for start in range(first, last, length):
        some = f"stored_us >= {start} AND stored_us < {start + length}"
        run(con, f"CREATE OR REPLACE TABLE cases AS FROM _all_cases WHERE {some}")
        replay += collect(con, sources)
        ((first_case, last_case),) = con.execute("SELECT min(id), max(id) FROM cases").fetchall()
        for side, model in models.items():
            for case in range(first_case, last_case + 1, _CASES_AT_ONCE):
                some = told(con, side, f"case_id BETWEEN {case} AND {case + _CASES_AT_ONCE - 1}")
                add_to_lists(con, side, with_facts(some), model)
    run(con, "CREATE OR REPLACE TABLE cases AS FROM _all_cases")
    return replay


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
