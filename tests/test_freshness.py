"""Fresh against hourly counters, on made-up days."""

from collections.abc import Mapping
from typing import Any

import duckdb
import numpy as np
import pytest

from live_ranking.features import batch, parity, stream
from live_ranking.learning import trees
from live_ranking.learning.kinds import Kind
from live_ranking.ranking import cases, freshness
from live_ranking.ranking.events import COUNTERS
from live_ranking.ranking.freshness import COUNTERS_FRESH, EVERYTHING, HOURLY, SIDES
from live_ranking.ranking.methods import KnownAuthors, Method, SharedLikes
from live_ranking.ranking.ranker import AUTHORS, COUNTER_NAMES, NUMBERS, SHARED, TOWERS
from live_ranking.ranking.towers import FoundByTowers
from tests.flink import needs_job
from tests.made_up_days import PEOPLE, made_up_days
from tests.made_up_models import AnyOrder, any_descriptions, any_towers
from tests.test_cases import CASE_DAY, load

pytestmark = needs_job


def prepared(seed: int = 2) -> tuple[duckdb.DuckDBPyConnection, Mapping[str, Method]]:
    events = made_up_days(seed)
    con = load(events)
    cases.draw(con, CASE_DAY, percent=100)
    towers = FoundByTowers(any_towers(PEOPLE[:8]), any_descriptions(events))
    return con, {SHARED: SharedLikes(), AUTHORS: KnownAuthors(), TOWERS: towers}


@pytest.fixture(scope="module")
def collected() -> duckdb.DuckDBPyConnection:
    con, sources = prepared()
    replay = freshness.collect(con, sources)
    assert replay.late == 0
    assert replay.compared > 100
    return con


def test_the_job_counts_until_a_minute_before_the_case(collected: duckdb.DuckDBPyConnection) -> None:
    con = collected
    a_minute_before = "time_us - 60000000"
    for side, known in (
        (HOURLY, "stored_us"), (COUNTERS_FRESH, a_minute_before), (EVERYTHING, a_minute_before),
    ):  # fmt: skip
        con.register("told", freshness.told(con, side))
        con.execute(f"""CREATE OR REPLACE TABLE asked AS
            SELECT row_number() OVER () AS id, case_id, {known} AS time_us, post, t.author, c.reader
            FROM told t JOIN cases c ON c.id = case_id""")
        batch.compute(con, COUNTERS, requests="asked", into="expected")
        names = ", ".join(COUNTER_NAMES)
        wanted = f"SELECT {names} FROM expected JOIN asked USING (id) ORDER BY case_id, post"
        expected, rows = con.execute(wanted).fetchnumpy(), freshness.told(con, side)
        assert rows.num_rows > 500
        for name in COUNTER_NAMES:
            values = np.ma.filled(expected[name].astype(float), np.nan)
            np.testing.assert_allclose(rows[name].to_numpy(), values, rtol=1e-6, err_msg=f"{side}: {name}")


def test_a_job_that_counts_differently_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    con, sources = prepared()
    compute = stream.compute

    def wrong(con: duckdb.DuckDBPyConnection, *args: Any, into: str, **options: Any) -> int:
        late = compute(con, *args, into=into, **options)
        if "post_likes_1h" in [row[0] for row in con.execute(f"DESCRIBE {into}").fetchall()]:
            con.execute(f"UPDATE {into} SET post_likes_1h = post_likes_1h + 1 WHERE id % 50 = 0")
        return late

    monkeypatch.setattr(stream, "compute", wrong)
    with pytest.raises(parity.Unproven, match="post_likes_1h"):
        freshness.collect(con, sources)


def test_only_the_counters_differ_for_the_same_posts(collected: duckdb.DuckDBPyConnection) -> None:
    hourly, fresh = (freshness.told(collected, side) for side in (HOURLY, COUNTERS_FRESH))
    others = [name for name in hourly.column_names if name not in COUNTER_NAMES]
    for name in others:
        np.testing.assert_array_equal(hourly[name].to_numpy(), fresh[name].to_numpy())
    assert not hourly["post_likes_1h"].equals(fresh["post_likes_1h"])
    assert set(hourly.column_names) == set(fresh.column_names) == {"case_id", "post", "author", *NUMBERS}


def test_an_hourly_job_does_not_know_the_newest_posts(collected: duckdb.DuckDBPyConnection) -> None:
    newer = {}
    for side in SIDES:
        collected.register("told", freshness.told(collected, side))
        ((newer[side],),) = collected.execute("""SELECT count(*)
            FROM told t JOIN posts p ON p.post = t.post JOIN cases c ON c.id = t.case_id
            WHERE p.since_us >= c.stored_us AND t.authors_place IS NOT NULL""").fetchall()
        collected.unregister("told")
    assert newer[HOURLY] == newer[COUNTERS_FRESH] == 0
    assert newer[EVERYTHING] > 0


def test_every_side_is_ranked_in_parts_as_in_one_go() -> None:
    con, sources = prepared()
    before = con.execute("FROM cases ORDER BY id").fetchall()
    models = dict.fromkeys(SIDES, AnyOrder())
    found = []
    for parts in (1, 3):
        assert freshness.rank(con, sources, models, parts=parts).late == 0
        found.append(con.execute("FROM lists ORDER BY ALL").fetchall())
        assert con.execute("FROM cases ORDER BY id").fetchall() == before
    assert found[0] == found[1]
    assert {row[0] for row in found[0]} == set(SIDES)


def test_newer_posts_are_reported_on_their_own() -> None:
    con = duckdb.connect()
    con.execute("""
        CREATE TABLE cases AS
        SELECT i AS id, i % 50 AS people, 36000000000 AS time_us FROM range(1, 401) t(i);
        CREATE TABLE answers AS SELECT id AS case_id, id::UBIGINT AS post FROM cases;
        CREATE TABLE posts AS
        SELECT id::UBIGINT AS post, time_us - if(id % 4 = 0, 60000000, 7200000000) AS since_us FROM cases;
        CREATE TABLE lists AS
        SELECT 'one' AS method, id AS case_id, id::UBIGINT AS post, 50 AS place FROM cases WHERE id % 4 > 0
        UNION ALL SELECT 'other', id, id, if(id % 8 = 0, 5, 50) FROM cases
    """)
    found = freshness.by_age(con, ["one", "other"])
    assert {name: each["right_answers"] for name, each in found.items()} == {
        "up to 1 hour": 100, "1 to 6 hours": 300, "6 to 24 hours": 0,
    }  # fmt: skip
    new, older = found["up to 1 hour"], found["1 to 6 hours"]
    assert new["share_among_the_first_30"]["one"]["value"] == 0
    assert new["share_among_the_first_30"]["other"]["value"] == 0.5
    assert new["share_among_the_first_100"]["other"]["value"] == 1
    assert older["share_among_the_first_30"]["other"]["value"] == 0
    assert older["share_among_the_first_100"]["other"]["more"]["value"] == 0


def test_each_side_learns_from_its_own_counters() -> None:
    con, sources = prepared()
    freshness.collect(con, sources, others=5)
    kind = Kind("trees", trees.fit, ())
    models = freshness.learn(con, kind, trees.Settings((), NUMBERS, 7, 10))
    assert list(models) == list(SIDES)
    counted = "SELECT count(*), sum(happened) FROM {}"
    ((rows, right),) = con.execute(counted.format("hourly")).fetchall()
    assert rows > 300
    assert 0 < right < rows
