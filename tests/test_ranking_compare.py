"""Methods on made-up networks where the right choice is known."""

from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pytest

from live_ranking.events import to_us
from live_ranking.ranking import cases, methods
from live_ranking.ranking.compare import compare
from live_ranking.ranking.events import NEVER
from live_ranking.ranking.methods import POPULAR, SharedLikes
from live_ranking.ranking.protocol import DAY, HOUR_US, LEARNING_DAYS

SHARED = "shared likes"
TASTES = 10


def compared(taste: float) -> dict[str, Any]:
    """Compare both methods on two days in which this share of the likes goes to posts of the reader's taste.

    The others go to any post. Some posts get many more likes than others.
    """
    readers, posts, likes = 300, 3000, 30_000
    random, start = np.random.default_rng(1), to_us(LEARNING_DAYS[0] - DAY)
    written, fame = np.sort(random.integers(0, 48 * HOUR_US, posts)), random.pareto(1.5, posts) + 0.1
    reader, at = random.integers(0, readers, likes), np.sort(random.integers(HOUR_US, 48 * HOUR_US, likes))
    liked = np.empty(likes, np.int64)
    for number, by_taste in enumerate(random.random(likes) < taste):
        first, last = np.searchsorted(written, [at[number] - 6 * HOUR_US, at[number]])
        offered = np.arange(first, last)
        if by_taste:
            offered = offered[offered % TASTES == reader[number] % TASTES]
        liked[number] = random.choice(offered, p=fame[offered] / fame[offered].sum())
    con = duckdb.connect(config={"threads": 1})
    con.register("written", pa.table({"post": np.arange(posts), "time_us": start + written}))
    con.register("given", pa.table({"reader": reader, "post": liked, "time_us": start + at}))
    con.execute(f"""
        CREATE TABLE posts AS SELECT post::UBIGINT AS post, 100000::UBIGINT AS author, ['en'] AS languages,
            false AS reply, false AS unsafe, time_us AS since_us, {NEVER} AS until_us FROM written;
        CREATE TABLE likes AS SELECT reader::UBIGINT AS reader, post::UBIGINT AS post,
            100000::UBIGINT AS author, min(time_us) AS since_us, {NEVER} AS until_us FROM given GROUP BY ALL
    """)
    cases.draw(con, LEARNING_DAYS[0], percent=100)
    methods.rank(con, {SHARED: SharedLikes()})
    return compare(con, [POPULAR, SHARED])


def test_shared_likes_win_if_people_have_tastes() -> None:
    found = compared(taste=0.8)
    assert found["choice"] == SHARED
    assert found["steps"][0]["better_by"]["low"] > 0.2


def test_popular_posts_stay_if_people_have_none() -> None:
    found = compared(taste=0)
    assert found["choice"] == POPULAR
    assert found["steps"][0]["better_by"]["low"] < 0


def test_what_comes_first_decides_and_not_what_is_found_later() -> None:
    con = duckdb.connect(config={"threads": 1})
    con.execute("""
        CREATE TABLE cases AS SELECT i AS id, i % 50 AS people, i % 8 AS likes FROM range(1, 401) t(i);
        CREATE TABLE answers AS SELECT id AS case_id, unnest([id, id + 1000])::UBIGINT AS post FROM cases;
        CREATE TABLE lists AS
        SELECT 'early' AS method, id AS case_id, 1 AS place, id::UBIGINT AS post FROM cases WHERE id % 2 = 0
        UNION ALL SELECT 'late', id, 50, id FROM cases UNION ALL SELECT 'late', id, 100, id + 1000 FROM cases
        UNION ALL SELECT 'late', id, 1, 5000 FROM cases
    """)
    for methods_ in (["late", "early"], ["early", "late"]):
        found = compare(con, methods_)
        assert found["choice"] == "early"
        measured = {name: each["methods"] for name, each in found["readers"].items()}
        assert measured["all"]["late"]["recall"]["value"] == 1
        assert measured["all"]["early"]["recall"]["value"] == 0.25
        assert measured["all"]["early"]["ndcg"]["value"] == pytest.approx(0.5 / (1 + 1 / np.log2(3)))
        assert measured["all"]["late"]["ndcg"]["value"] == 0
    assert {name: each["cases"] for name, each in found["readers"].items()} == {
        "all": 400,
        "few likes": 250,
        "many likes": 150,
    }
