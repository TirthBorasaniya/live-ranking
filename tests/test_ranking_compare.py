"""Methods on made-up networks where the right choice is known."""

from typing import Any

import duckdb
import numpy as np
import pytest

from live_ranking.ranking import cases, methods
from live_ranking.ranking.compare import compare
from live_ranking.ranking.methods import POPULAR, SharedLikes
from live_ranking.ranking.protocol import DAY, LEARNING_DAYS
from tests.tastes import Tastes

SHARED = "shared likes"


def compared(taste: float) -> dict[str, Any]:
    """Compare both methods on the second of two days."""
    con = duckdb.connect(config={"threads": 1})
    Tastes.draw(taste).fill(con, LEARNING_DAYS[0] - DAY)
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
