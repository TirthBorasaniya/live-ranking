"""What a ranker knows about its candidates, and how it learns from them."""

from collections.abc import Mapping
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pytest

from live_ranking.features import batch
from live_ranking.learning import logistic, trees
from live_ranking.learning.facts import Floats
from live_ranking.ranking import cases, methods
from live_ranking.ranking.events import COUNTERS
from live_ranking.ranking.methods import POPULAR, KnownAuthors, Method, SharedLikes
from live_ranking.ranking.ranker import (
    AUTHORS,
    COUNTER_NAMES,
    FACTS,
    NUMBERS,
    SHARED,
    TOWERS,
    Candidates,
    add_to_lists,
    found_by,
    hourly_rows,
    numbers_from,
    with_facts,
)
from live_ranking.ranking.towers import FoundByTowers
from tests.made_up_days import PEOPLE, made_up_days
from tests.made_up_models import any_descriptions, any_towers
from tests.test_cases import CASE_DAY, load

EACH = 12


def collected(seed: int = 1, *, others: int | None = None) -> tuple[duckdb.DuckDBPyConnection, pa.Table]:
    """Return all candidates of a made-up day."""
    events = made_up_days(seed)
    con = load(events)
    cases.draw(con, CASE_DAY, percent=100)
    towers = FoundByTowers(any_towers(PEOPLE[:8]), any_descriptions(events))
    sources: Mapping[str, Method] = {SHARED: SharedLikes(), AUTHORS: KnownAuthors(), TOWERS: towers}
    candidates = Candidates(sources, each=EACH, others=others)
    return con, pa.concat_tables(list(hourly_rows(con, candidates)))


def test_the_counters_are_those_of_the_last_stored_hour() -> None:
    con, rows = collected()
    con.register("rows", rows)
    con.execute("""CREATE TABLE asked AS
        SELECT row_number() OVER () AS id, case_id, stored_us AS time_us, post, p.author, c.reader
        FROM rows JOIN cases c ON c.id = case_id JOIN posts p USING (post)""")
    batch.compute(con, COUNTERS, requests="asked", into="expected")
    names = ", ".join(COUNTER_NAMES)
    wanted = f"SELECT {names} FROM expected JOIN asked USING (id) ORDER BY case_id, post"
    expected = con.execute(wanted).fetchnumpy()
    ((asked, hours),) = con.execute("SELECT count(*), count(DISTINCT time_us) FROM asked").fetchall()
    assert asked == rows.num_rows > 500
    assert hours > 15
    for name in COUNTER_NAMES:
        found = rows[name].to_numpy()
        np.testing.assert_allclose(found, np.ma.filled(expected[name].astype(float), np.nan), rtol=1e-6)
        assert np.nansum(np.abs(found)) > 0 or "reposts" in name, "nobody reposts on the made-up days"


def test_candidates_are_the_first_posts_of_each_method() -> None:
    con, rows = collected()
    con.register("rows", rows)
    towers = FoundByTowers(any_towers(PEOPLE[:8]), any_descriptions(made_up_days(1)))
    sources: Mapping[str, Method] = {SHARED: SharedLikes(), AUTHORS: KnownAuthors(), TOWERS: towers}
    methods.rank(con, sources, only_answers=False)
    popular = con.execute(
        "SELECT count(*) FROM lists WHERE method = 'popular' AND place <= ?", [EACH]
    ).fetchall()
    assert popular == con.execute("SELECT count(popular_place) FROM rows").fetchall()
    for name in (POPULAR, *sources):
        # The lists of the methods go on with popular posts. The candidates do not count these as found.
        wrong = f"""SELECT count(*) FROM rows r LEFT JOIN lists l
            ON l.case_id = r.case_id AND l.post = r.post AND l.method = '{name}'
            WHERE r.{name}_place IS NOT NULL AND r.{name}_place IS DISTINCT FROM l.place"""
        assert con.execute(wrong).fetchall() == [(0,)]
        ((most,),) = con.execute(f"SELECT max({name}_place) FROM rows").fetchall()
        assert (most == EACH) if name != POPULAR else (3 < most <= EACH)
    pairs = "SELECT count(*), count(DISTINCT (case_id, post)) FROM rows"
    ((every, different),) = con.execute(pairs).fetchall()
    assert every == different


def test_the_other_methods_find_the_same_posts_without_the_towers() -> None:
    con, every = collected()
    left = (POPULAR, SHARED, AUTHORS)
    sources: Mapping[str, Method] = {SHARED: SharedLikes(), AUTHORS: KnownAuthors()}
    own = pa.concat_tables(list(hourly_rows(con, Candidates(sources, each=EACH))))
    names = ["case_id", "post", "author", *numbers_from(left)]
    assert found_by(every, left).select(names).equals(own.select(names))
    assert 500 < own.num_rows < every.num_rows == found_by(every, (*left, TOWERS)).num_rows
    assert set(NUMBERS) - set(names) == {"towers_place", "towers_score"}
    assert numbers_from((*left, TOWERS)) == NUMBERS


def test_the_age_of_a_post_counts_at_the_moment_of_the_case() -> None:
    con, rows = collected()
    con.register("rows", rows)
    wrong = """SELECT count(*) FROM rows r JOIN cases c ON c.id = r.case_id JOIN posts p ON p.post = r.post
        WHERE abs(r.age - (c.time_us - p.since_us) / 3.6e9) > 1e-4"""
    assert con.execute(wrong).fetchall() == [(0,)]


def test_the_score_of_the_towers_is_told_for_every_known_post() -> None:
    con, rows = collected()
    score, place = rows["towers_score"].to_numpy(), rows["towers_place"].to_numpy()
    known = con.execute("SELECT id, stored_us FROM cases").fetchnumpy()
    assert not np.isnan(score[~np.isnan(place)]).any()
    assert (~np.isnan(score)).sum() > (~np.isnan(place)).sum()
    assert np.nanmax(score) == 0
    case = rows["case_id"].to_numpy()
    for one in known["id"][:20]:
        some = (case == one) & ~np.isnan(place)
        order = np.argsort(place[some])
        assert (np.diff(score[some][order]) <= 0).all()


def test_some_other_posts_stand_for_all_of_them() -> None:
    con, every = collected()
    _, some = collected(others=1)
    con.register("every", every)
    con.register("few", some)
    answers = "SELECT case_id, post FROM every SEMI JOIN answers USING (case_id, post) ORDER BY ALL"
    kept = "SELECT case_id, post FROM few WHERE happened = 1 ORDER BY ALL"
    assert con.execute(answers).fetchall() == con.execute(kept).fetchall() != []
    counted = (
        "SELECT case_id, count(*) FROM every ANTI JOIN answers USING (case_id, post) GROUP BY 1 ORDER BY 1"
    )
    weighed = "SELECT case_id, sum(weight) FROM few WHERE happened = 0 GROUP BY 1 ORDER BY 1"
    assert con.execute(counted).fetchall() == con.execute(weighed).fetchall()
    ((most,),) = con.execute(
        "SELECT max(n) FROM (SELECT count(*) AS n FROM few WHERE happened = 0 GROUP BY case_id)"
    ).fetchall()
    assert most == 1
    several = (
        "SELECT count(*) FROM (SELECT 1 FROM few WHERE happened = 1 GROUP BY case_id HAVING count(*) > 1)"
    )
    assert con.execute(several).fetchall()[0][0] > 5


def test_a_ranker_learns_from_the_same_numbers_that_it_sees_later() -> None:
    _, every = collected()
    con, some = collected(others=3)
    con.register("every", every)
    con.register("few", some)
    same = " AND ".join(f"e.{name} IS NOT DISTINCT FROM f.{name}" for name in NUMBERS)
    counted = f"SELECT count(*), count(*) FILTER ({same}) FROM every e JOIN few f USING (case_id, post)"
    assert con.execute(counted).fetchall() == [(some.num_rows, some.num_rows)]


def test_steps_name_the_size_of_a_number() -> None:
    row = {name: [1.0, None] for name in NUMBERS} | {"post_likes_1h": [6.0, 0.0], "age": [3.0, 0.0]}
    row |= {"towers_score": [-1.2, -900.0], "shared_score": [0.25, 0.0]}
    rows = pa.table({name: pa.array(values, pa.float32()) for name, values in row.items()})
    found = with_facts(rows).select(list(FACTS)).to_pylist()
    first, second = ({name.removesuffix("_step"): value for name, value in each.items()} for each in found)
    assert (first["post_likes_1h"], second["post_likes_1h"]) == ("5", "0")
    assert (first["age"], second["age"]) == ("8", "0")
    assert (first["towers_score"], second["towers_score"]) == ("-3", "-60")
    assert (first["shared_score"], second["shared_score"]) == ("-4", "-60")
    assert (first["post_waited_24h"], second["post_waited_24h"]) == ("2", None)


class Backwards:
    """Orders the candidates by the place that shared likes gave them, from the last to the first."""

    def predict(self, table: pa.Table) -> Floats:
        place: Floats = np.nan_to_num(table["shared_place"].to_numpy().astype(np.float64), nan=0)
        return place


def test_the_model_decides_the_order() -> None:
    con = load(made_up_days(1))
    cases.draw(con, CASE_DAY, percent=100)
    methods.rank(con, {SHARED: SharedLikes()}, length=EACH, only_answers=False)
    for rows in hourly_rows(con, Candidates({SHARED: SharedLikes()}, each=EACH)):
        add_to_lists(con, "backwards", rows, Backwards(), only_answers=False)
    ((first,),) = con.execute("SELECT min(id) FROM cases WHERE likes > 5").fetchall()
    listed = "SELECT post FROM lists WHERE method = ? AND case_id = ? ORDER BY place"
    own, turned = (con.execute(listed, [name, first]).fetchall() for name in (SHARED, "backwards"))
    assert len(own) == EACH
    assert turned[:EACH] == own[::-1]


@pytest.mark.parametrize("kind", ["logistic", "trees"])
def test_a_ranker_learns_from_candidates(kind: str) -> None:
    con, rows = collected(others=10)
    known, happened, weight = with_facts(rows), rows["happened"].to_numpy(), rows["weight"].to_numpy()
    model: Any
    if kind == "logistic":
        model = logistic.fit(known, happened, weight, logistic.Settings(FACTS, 5, rare=3))
    else:
        model = trees.fit(known, happened, weight, trees.Settings((), NUMBERS, 7, 30))
    methods.rank(con, {})
    for each in hourly_rows(con, Candidates({SHARED: SharedLikes()}, each=EACH)):
        add_to_lists(con, "ranker", with_facts(each), model)
    early = compare_first(con)
    assert early["ranker"] > early[POPULAR]


def compare_first(con: duckdb.DuckDBPyConnection) -> dict[str, float]:
    """Return the average of 1 / place for the right answers. There are too few readers for intervals."""
    rows = "SELECT method, sum(1 / place) / (SELECT count(*) FROM answers) FROM lists GROUP BY method"
    return dict(con.execute(rows).fetchall())
