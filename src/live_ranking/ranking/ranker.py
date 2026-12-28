"""The second step of the ranking: puts the posts that several methods found into one order.

For each case, the first posts of every method are put together. A model then predicts how likely the reader
likes each of them, from the shared counters, the age of the post, and what the methods say about it.
"""

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from functools import reduce
from typing import Final

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
from numpy.typing import NDArray

from live_ranking.features import batch
from live_ranking.features.definitions import Definitions
from live_ranking.learning.kinds import Model
from live_ranking.ranking import methods
from live_ranking.ranking.events import COUNTERS, run, table
from live_ranking.ranking.methods import POPULAR, Method, Popular, put_in_order
from live_ranking.ranking.protocol import LOOK_BACK_US
from live_ranking.ranking.towers import FoundByTowers

# The methods whose posts are put together.
SHARED: Final = "shared"
AUTHORS: Final = "authors"
TOWERS: Final = "towers"
SOURCES: Final = (POPULAR, SHARED, AUTHORS, TOWERS)
# How many posts each of them may add.
EACH: Final = 200

COUNTER_NAMES: Final = tuple(each.name for each in COUNTERS.features)
PLACES: Final = tuple(f"{source}_place" for source in SOURCES)
SCORES: Final = (f"{SHARED}_score", f"{TOWERS}_score")
# What a model knows about a post. A missing place says that this method did not find the post.
NUMBERS: Final = (*COUNTER_NAMES, "age", *PLACES, *SCORES)
# Models that know facts instead of numbers get the step in which a number lies. A step is a half to a quarter
# of a doubling, except for the score of the towers, which is a logarithm already.
FACTS: Final = tuple(f"{name}_step" for name in NUMBERS)
_LAST_STEP: Final = 60
_LABELS: Final = pa.array([str(step) for step in range(-_LAST_STEP, _LAST_STEP + 1)])

_CANDIDATES: Final = f"""
CREATE OR REPLACE TEMP TABLE _candidates AS
SELECT f.case_id, f.post, any_value(o.author) AS author, any_value(o.since_us) AS since_us,
    {", ".join(f"max(f.place) FILTER (f.source = '{source}') AS {source}_place" for source in SOURCES)},
    max(f.score) FILTER (f.source = '{SHARED}') AS {SHARED}_score
FROM _found f JOIN _offered o USING (post) GROUP BY f.case_id, f.post
"""
# A model learns from all right answers and from some of the other posts. These stand for all others.
_SOME: Final = """
CREATE OR REPLACE TEMP TABLE _candidates AS
SELECT * EXCLUDE (number, others) REPLACE (happened::DOUBLE AS happened),
    if(happened, 1, others / least(others, {others}))::DOUBLE AS weight
FROM (
    SELECT k.*, a.post IS NOT NULL AS happened,
        row_number() OVER (PARTITION BY k.case_id, a.post IS NULL ORDER BY hash(k.post, k.case_id)) AS number,
        count(*) FILTER (a.post IS NULL) OVER (PARTITION BY k.case_id) AS others
    FROM _candidates k LEFT JOIN answers a ON a.case_id = k.case_id AND a.post = k.post
) WHERE happened OR number <= {others}
"""
_TOLD: Final = f"""
CREATE OR REPLACE TEMP TABLE _candidates AS
SELECT k.* EXCLUDE (since_us)
        REPLACE ({", ".join(f"k.{name}::FLOAT AS {name}" for name in (*PLACES, SCORES[0]))}),
    ((c.time_us - k.since_us) / 3.6e9)::FLOAT AS age, t.{SCORES[1]}
FROM _candidates k JOIN _batch c ON c.id = k.case_id JOIN _by_towers_score t USING (case_id, post)
"""
_ROWS: Final = f"""
SELECT k.*, {", ".join(f"n.{name}::FLOAT AS {name}" for name in COUNTER_NAMES)}
FROM {{candidates}} k JOIN ({{counters}}) n USING (case_id, post) ORDER BY k.case_id, k.post
"""


def numbers_from(sources: Collection[str]) -> tuple[str, ...]:
    """Return the NUMBERS that are left if only these methods add posts."""
    others = {
        f"{source}_{what}" for source in SOURCES if source not in sources for what in ("place", "score")
    }
    return tuple(name for name in NUMBERS if name not in others)


def hourly_counters(con: duckdb.DuckDBPyConnection, hour: int, candidates: str) -> str:
    """Return a query for case_id, post and the counters of some candidates at the end of a stored hour.

    ``candidates`` is a table with case_id, post and author. Its cases share this hour, so each post, author
    and reader is counted once.
    """
    window = f"time_us >= {hour - LOOK_BACK_US} AND time_us < {hour}"
    run(con, f"CREATE OR REPLACE TEMP VIEW _recent AS FROM events WHERE {window}")
    readers = f"(SELECT DISTINCT reader FROM cases WHERE id IN (SELECT case_id FROM {candidates}))"
    liked = window.replace("time_us", "since_us")
    for keys, wanted in (
        ("post", f"SELECT DISTINCT post FROM {candidates}"),
        ("author", f"SELECT DISTINCT author FROM {candidates}"),
        ("reader", f"FROM {readers}"),
        (
            "reader, author",
            f"SELECT DISTINCT reader, author FROM likes SEMI JOIN {readers} USING (reader) WHERE {liked}",
        ),
    ):
        some = Definitions(tuple(each for each in COUNTERS.features if ", ".join(each.per) == keys))
        run(
            con,
            "CREATE OR REPLACE TEMP TABLE _wanted AS"
            f" SELECT row_number() OVER () AS id, {hour}::BIGINT AS time_us, * FROM ({wanted})",
        )
        batch.compute(con, some, events="_recent", requests="_wanted", into="_counts")
        run(
            con,
            f"CREATE OR REPLACE TEMP TABLE _by_{keys.replace(', ', '_')} AS"
            " SELECT * EXCLUDE (id, time_us) FROM _wanted JOIN _counts USING (id)",
        )
    columns = [
        each.name if each.combine == "since" else f"coalesce({each.name}, 0) AS {each.name}"
        for each in COUNTERS.features
    ]
    return f"""SELECT k.case_id, k.post, {", ".join(columns)}
        FROM {candidates} k JOIN cases c ON c.id = k.case_id
        LEFT JOIN _by_post p ON p.post = k.post LEFT JOIN _by_author a ON a.author = k.author
        LEFT JOIN _by_reader r ON r.reader = c.reader
        LEFT JOIN _by_reader_author b ON b.reader = c.reader AND b.author = k.author"""


@dataclass(slots=True)
class Candidates:
    """Puts together what several methods find for a case.

    With ``others``, there are only rows to learn from: all right answers that were found, with 1 in
    ``happened``, and that many other posts per case.
    """

    sources: Mapping[str, Method]
    each: int = EACH
    others: int | None = None

    def prepare(self, con: duckdb.DuckDBPyConnection, hour: int) -> None:
        for source in self.sources.values():
            source.prepare(con, hour)

    def find(self, con: duckdb.DuckDBPyConnection) -> None:
        """Create ``_candidates`` for the cases in ``_batch``.

        It has case_id, post, author, and what the ranker knows about a post except for the counters. If
        there are ``others``, it also has happened and weight.
        """
        run(
            con,
            "CREATE OR REPLACE TEMP TABLE _found"
            " (source VARCHAR, case_id BIGINT, post UBIGINT, score DOUBLE, place BIGINT)",
        )
        for name, source in {POPULAR: Popular(), **self.sources}.items():
            put_in_order(con, source.find(con), length=self.each)
            run(
                con, "INSERT INTO _found BY NAME SELECT $source AS source, * FROM _in_order", {"source": name}
            )
        run(con, _CANDIDATES)
        pairs = table(con, "SELECT case_id, post FROM _candidates ORDER BY case_id, post")
        con.register("_by_towers_score", pairs.append_column(SCORES[1], pa.array(self._towers_scores(pairs))))
        run(con, _TOLD)
        con.unregister("_by_towers_score")
        if self.others is not None:
            run(con, _SOME.format(others=self.others))

    def _towers_scores(self, pairs: pa.Table) -> NDArray[np.float32]:
        """Return how far the score of the towers is below that of the reader's best candidate."""
        towers = self.sources.get(TOWERS)
        if not isinstance(towers, FoundByTowers) or not pairs.num_rows:
            return np.full(pairs.num_rows, np.nan, np.float32)
        case = pairs["case_id"].to_numpy()
        scores = towers.scores(case, pairs["post"].to_numpy())
        starts = np.flatnonzero(np.diff(case, prepend=case[0] - 1))
        best = np.repeat(np.fmax.reduceat(scores, starts), np.diff(starts, append=len(case)))
        return np.asarray(scores - best, np.float32)


def rows(con: duckdb.DuckDBPyConnection, candidates: str, counters: str) -> pa.Table:
    """Return the candidates in a table with their counters, which a query gives by case_id and post."""
    return table(con, _ROWS.format(candidates=candidates, counters=counters))


def hourly_rows(con: duckdb.DuckDBPyConnection, candidates: Candidates) -> Iterator[pa.Table]:
    """Go through all cases, some at a time, and return what an hourly job had stored about their candidates.

    The rows have case_id, post, author and the numbers of the candidate, in the order of case and post.
    """
    for hour, batches in methods.batches(con, "stored_us"):
        methods.prepare_hour(con, hour)
        candidates.prepare(con, hour)
        parts = []
        for number, _ in enumerate(batches):
            candidates.find(con)
            run(
                con,
                f"{'INSERT INTO _of_hour' if number else 'CREATE OR REPLACE TEMP TABLE _of_hour AS'}"
                " FROM _candidates",
            )
            parts += con.execute("SELECT min(id), max(id) FROM _batch").fetchall()
        run(con, f"CREATE OR REPLACE TEMP TABLE _counted AS {hourly_counters(con, hour, '_of_hour')}")
        for first, last in parts:
            some = f"WHERE case_id BETWEEN {first} AND {last}"
            yield rows(con, f"(FROM _of_hour {some})", f"FROM _counted {some}")


def found_by(rows: pa.Table, sources: Collection[str]) -> pa.Table:
    """Return the candidates that at least one of these methods found."""
    return rows.filter(reduce(pc.or_, [pc.is_valid(rows[f"{source}_place"]) for source in sources]))


def with_facts(rows: pa.Table) -> pa.Table:
    """Add a column of text for each number: the step in which it lies, or nothing if it is missing.

    Models need these columns next to the numbers.
    """
    for name in NUMBERS:
        number = rows[name].to_numpy().astype(np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            if name == f"{TOWERS}_score":
                step = 2 * number
            elif name == f"{SHARED}_score":
                step = 2 * np.log2(number)
            else:
                step = (4 if name == "age" else 2) * np.log2(1 + np.maximum(number, 0))
        missing = np.isnan(step)
        place = np.clip(np.floor(np.where(missing, 0, step)), -_LAST_STEP, _LAST_STEP) + _LAST_STEP
        labels = _LABELS.take(pa.array(place.astype(np.int64), mask=missing))
        rows = rows.append_column(f"{name}_step", labels)
    return rows


def add_to_lists(
    con: duckdb.DuckDBPyConnection, name: str, rows: pa.Table, model: Model, *, only_answers: bool = True
) -> None:
    """Put candidates into the order of a model, and add them to the ``lists`` of ``methods.rank``."""
    scores = pa.array(model.predict(rows))
    con.register("_scored", rows.select(["case_id", "post"]).append_column("score", scores))
    run(
        con,
        f"""INSERT INTO lists BY NAME SELECT $name AS method, * FROM (
            SELECT *, row_number() OVER (PARTITION BY case_id ORDER BY score::FLOAT DESC, post) AS place
            FROM _scored
        ) {"SEMI JOIN answers USING (case_id, post)" if only_answers else ""}""",
        {"name": name},
    )
    con.unregister("_scored")
