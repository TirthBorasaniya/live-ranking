"""The final test of the ranker for Bluesky. docs/ranker-protocol.md says what it answers, and why.

The test day is opened once, by ``run``. ``rehearse`` does the same with the settings day in its place.
"""

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from live_ranking.ranking import cases, chosen, methods
from live_ranking.ranking import freshness as fresh
from live_ranking.ranking.choose import AUTHORS, FRESH_PERCENT, SHARED, loaded, rank_with, three_rankers
from live_ranking.ranking.compare import compare
from live_ranking.ranking.methods import POPULAR
from live_ranking.ranking.protocol import DAY, SETTINGS_DAY, TEST_DAY
from live_ranking.ranking.ranker import Candidates
from live_ranking.storage.store import Store

RESULT: Final = "ranker-test.json"
RANKER: Final = "ranker"


class Refused(Exception):
    """The test day is not opened under these conditions."""


def run(store: Store, result: Path | None) -> dict[str, Any]:
    """Open the test day. ``result`` is the file for the report, and must not exist yet."""
    if result is None or result.name != RESULT:
        raise Refused(f"the test day is opened only for a report in results/{RESULT}")
    if result.exists():
        raise Refused(f"the test day has been opened before, for {result}")
    return _report(store, TEST_DAY)


def rehearse(store: Store) -> dict[str, Any]:
    """Do the same on the settings day."""
    return _report(store, SETTINGS_DAY)


def _report(store: Store, day: datetime) -> dict[str, Any]:
    """Answer both questions for a day, with models that learned on the learning days."""
    models, replay = three_rankers(store)
    with loaded(store, day - DAY, day + DAY, sealed=day != TEST_DAY) as con:
        told = cases.draw(con, day)
        methods.rank(con, {AUTHORS: chosen.KNOWN_AUTHORS, SHARED: chosen.SHARED_LIKES})
        reached = rank_with(con, Candidates(chosen.SOURCES), {RANKER: models[fresh.HOURLY]})
        order = {
            "cases": told,
            "right_answers_among_the_candidates": reached["all"],
            "candidates_per_case": reached["candidates_per_case"],
            "readers": compare(con, [POPULAR, AUTHORS, SHARED, RANKER])["readers"],
            "by_age_of_the_liked_post": fresh.by_age(con, [SHARED, RANKER]),
        }
        told = cases.draw(con, day, percent=FRESH_PERCENT)
        replay += fresh.rank(con, chosen.SOURCES, models)
        freshness = {
            "cases": told,
            "percent_of_the_readers": FRESH_PERCENT,
            "events_too_late_for_the_job": replay.late,
            "values_of_the_job_compared_with_sql": replay.compared,
            "readers": compare(con, fresh.SIDES)["readers"],
            "by_age_of_the_liked_post": fresh.by_age(con, fresh.SIDES),
        }
    return {
        "day": day.date().isoformat(),
        "questions": [
            _answer(f"does the ranker beat {SHARED}, the best simple method?", order, RANKER, SHARED),
            _answer("does fresh data beat hourly data?", freshness, fresh.EVERYTHING, fresh.HOURLY),
        ],
        "order": order,
        "freshness": freshness,
    }


def _answer(question: str, measured: Mapping[str, Any], name: str, than: str) -> dict[str, Any]:
    """Say whether one order has more NDCG than another one. It is open if the interval includes zero."""
    more = measured["readers"]["all"]["methods"][name]["more_ndcg_than"][than]
    answer = "yes" if more["low"] > 0 else "no, less" if more["high"] < 0 else "open"
    return {"question": question, "more_ndcg": more, "answer": answer}
