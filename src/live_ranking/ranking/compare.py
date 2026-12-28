"""Compares methods by how early their lists show what readers liked next."""

from collections.abc import Iterable, Mapping, Sequence
from functools import partial
from typing import Any, Final

import duckdb
import numpy as np
from numpy.typing import NDArray

from live_ranking.learning.facts import Floats
from live_ranking.learning.measures import by_people, choose, gained, ndcg, ratio, recall, with_interval
from live_ranking.ranking.protocol import FOUND_AMONG, MANY_LIKES, SEEN_FIRST

_CASES: Final = """
SELECT c.id, c.people, c.likes, count(*) AS answers FROM cases c JOIN answers a ON a.case_id = c.id
GROUP BY ALL ORDER BY c.id
"""
_PLACES: Final = "SELECT case_id, place FROM lists SEMI JOIN answers USING (case_id, post) WHERE method = ?"


def measure(
    con: duckdb.DuckDBPyConnection, methods: Iterable[str]
) -> tuple[dict[str, NDArray[np.int64]], dict[str, Floats], dict[str, Floats]]:
    """Return the cases, and the recall and the NDCG of each method for each case."""
    cases = con.execute(_CASES).fetchnumpy()
    recalls: dict[str, Floats] = {}
    ndcgs: dict[str, Floats] = {}
    for method in methods:
        found = con.execute(_PLACES, [method]).fetchnumpy()
        case, place = np.searchsorted(cases["id"], found["case_id"]), found["place"]
        recalls[method] = recall(cases["answers"], case, place, first=FOUND_AMONG)
        ndcgs[method] = ndcg(cases["answers"], case, place, first=SEEN_FIRST)
    return cases, recalls, ndcgs


def compare(con: duckdb.DuckDBPyConnection, methods: Sequence[str]) -> dict[str, Any]:
    """Measure the ``lists`` of some methods, which are named from the simplest to the most complex.

    The simplest method stays unless a later one has a higher NDCG beyond chance. Every case counts the same.
    Readers with few and with many likes are also shown on their own, but do not decide.
    """
    cases, recalls, ndcgs = measure(con, methods)
    many = cases["likes"] >= MANY_LIKES
    readers = {"all": np.full(len(many), True), "few likes": ~many, "many likes": many}
    choice, steps = choose(methods, _sums(cases["people"], ndcgs, readers["all"]), gained, "method")
    return {
        "readers": {
            name: _report(cases["people"], recalls, ndcgs, rows)
            for name, rows in readers.items()
            if rows.any()
        },
        "steps": steps,
        "choice": choice,
    }


def _report(
    people: NDArray[np.int64],
    recalls: Mapping[str, Floats],
    ndcgs: Mapping[str, Floats],
    rows: NDArray[np.bool_],
) -> dict[str, Any]:
    methods, found, early = list(ndcgs), _sums(people, recalls, rows), _sums(people, ndcgs, rows)
    return {
        "cases": int(rows.sum()),
        "methods": {
            method: {
                "recall": with_interval(found, partial(ratio, part=number, whole=-1)),
                "ndcg": with_interval(early, partial(ratio, part=number, whole=-1)),
                "more_ndcg_than": {
                    methods[simpler]: with_interval(early, partial(gained, simpler=simpler, other=number))
                    for simpler in range(number)
                },
            }
            for number, method in enumerate(methods)
        },
    }


def _sums(people: NDArray[np.int64], values: Mapping[str, Floats], rows: NDArray[np.bool_]) -> Floats:
    """Add up the values of each group of readers. The last column has the number of cases."""
    return by_people(people[rows], *(each[rows] for each in values.values()), np.ones(int(rows.sum())))
