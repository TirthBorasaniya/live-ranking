"""The final test of the click models and the bids. docs/ads-protocol.md says what it does, and why.

The test days are opened once, by ``run``. ``rehearse`` does the same with the last training days in their
place, which are made to look like the test files.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa

from ad_bidding import bidding, clicks, compare, protocol
from ad_bidding.bidding import BUDGETS, FIXED_BIDS, MAIN_BUDGET, STRATEGIES, Campaign, Result
from ad_bidding.bids import best_fixed_bid, clicks_of_fixed_bid
from ad_bidding.clicks import Period
from ad_bidding.compare import KINDS, MEASURED_DAYS, Ads
from ad_bidding.dataset import CAMPAIGNS, open_test, open_training
from live_ranking.learning.kinds import learn
from live_ranking.learning.measures import gained, with_interval

RESULT: Final = "ad-test.json"
# Predicted clicks are to be this close to the real ones in each month.
GOAL: Final = 0.10
# Clicks of a fixed bid with one budget for all test days, from Table 5 in https://arxiv.org/abs/1407.7073.
PUBLISHED_CLICKS: Final = {
    "1/2": {"all": 1909, "June": 1164, "October": 745},
    "1/8": {"all": 628, "June": 328, "October": 300},
    "1/32": {"all": 242, "June": 110, "October": 132},
}


def _test_days() -> tuple[Period, ...]:
    """Return a period for all campaigns with the same test days, in the order of the days."""
    same: dict[tuple[str, str], list[str]] = {}
    for name, facts in CAMPAIGNS.items():
        same.setdefault(tuple(facts["test"]), []).append(name)
    return tuple(
        Period(
            "June" if CAMPAIGNS[names[0]]["season"] == 2 else "October",
            tuple(names),
            date.fromisoformat(first),
            date.fromisoformat(last),
        )
        for (first, last), names in sorted(same.items())
    )


TEST_DAYS: Final = _test_days()


class Refused(Exception):
    """The test days are not opened under these conditions."""


def run(folder: Path, result: Path | None) -> dict[str, Any]:
    """Open the test days. ``result`` is the file for the report, and must not exist yet."""
    if result is None or result.name != RESULT:
        raise Refused(f"the test days are opened only for a report in results/{RESULT}")
    if result.exists():
        raise Refused(f"the test days have been opened before, for {result}")
    with open_test(folder) as con:
        found = _report(con, TEST_DAYS)
    for budget, published in PUBLISHED_CLICKS.items():
        found["fixed_bid_by_the_published_rules"][budget]["published"] = published
    return found


def rehearse(folder: Path) -> dict[str, Any]:
    """Do the same on the last training days."""
    with open_training(folder) as con:
        _stand_in(con)
        return _report(con, MEASURED_DAYS)


def _stand_in(con: duckdb.DuckDBPyConnection) -> None:
    """Create ``offered`` from the last training days, as the test files would show them.

    They do not say when an ad was clicked, and hold only part of the ads of a day.
    """
    parts = []
    for period in MEASURED_DAYS:
        for name in period.campaigns:
            before = f"campaign = '{name}' AND day < DATE '{period.first}'"
            usual = f"(SELECT count(*) / count(DISTINCT day) FROM ads WHERE {before})"
            parts.append(f"""SELECT * REPLACE (NULL::BIGINT AS click_us) FROM ads WHERE campaign = '{name}'
                AND hash(bid_id, 2) % 100000 < {100_000 * per_day(name):.0f} / {usual}""")
    con.execute(f"CREATE VIEW offered AS {' UNION ALL '.join(parts)}")


def per_day(name: str) -> float:
    """Return the published number of ads per test day. Nothing else is known about them in advance."""
    first, last = (date.fromisoformat(day) for day in CAMPAIGNS[name]["test"])
    return float(CAMPAIGNS[name]["published"]["test"]["ads"] / ((last - first).days + 1))


def _report(con: duckdb.DuckDBPyConnection, periods: Sequence[Period]) -> dict[str, Any]:
    clicks.prepare(con, periods, "offered")
    predicted: list[pa.Table] = []
    campaigns: list[Campaign] = []
    for period in periods:
        rows = clicks.learning_rows(con, period.first)
        models = learn(rows, {kind.name: (kind, protocol.MODELS[kind.name]) for kind in KINDS})
        predicted.append(compare.predict(con, period, models, "offered"))
        past = bidding.past_days(rows, models[protocol.CLICK_MODEL])
        requests = {name: per_day(name) for name in period.campaigns}
        campaigns += bidding.offered_days(period, past, predicted[-1], protocol.CLICK_MODEL, requests)
    ads = Ads(pa.concat_tables(predicted))
    level = compare.report_level(ads, protocol.CLICK_MODEL, protocol.LEVEL)
    results = [each for one in campaigns for each in bidding.bid(one, protocol.PACE, protocol.PRICE_EVIDENCE)]
    return {
        "ads": {one.name: sum(len(day.price) for day in one.days) for one in campaigns},
        "click_models": {
            "comparison": compare.report_models(ads, [kind.name for kind in KINDS], protocol.LEVEL),
            "level": level,
            "goal": _goal(level["predicted_per_click"]["period"]),
        },
        "bids": {
            "questions": _answers(results),
            "comparison": {budget: bidding.report_bids(results, budget) for budget in BUDGETS},
        },
        "fixed_bid_by_the_published_rules": _published_rules(campaigns),
    }


def _goal(predicted: Mapping[str, Mapping[str, float]]) -> dict[str, Any]:
    """Say for each month whether the predicted clicks were close enough to the real ones."""
    return {
        month: {"predicted_per_click": found["moving"], "met": abs(found["moving"] - 1) <= GOAL}
        for month, found in predicted.items()
    }


def _answers(results: Sequence[Result]) -> list[dict[str, Any]]:
    """Answer the two questions of the protocol in their order. The second counts only after a yes."""
    counted = bidding.clicks_by_people([each for each in results if each.budget == MAIN_BUDGET])
    answers: list[dict[str, Any]] = []
    for number in (1, 2):
        more = with_interval(counted, partial(gained, simpler=number - 1, other=number))
        name, simpler = STRATEGIES[number], STRATEGIES[number - 1]
        answers.append(
            {
                "question": f"does the {name} buy more clicks than the {simpler}?",
                "more": more,
                "answer": "yes" if more["low"] > 0 else "no, fewer" if more["high"] < 0 else "open",
                "counts": all(each["answer"] == "yes" for each in answers),
            }
        )
    return answers


def _published_rules(campaigns: Sequence[Campaign]) -> dict[str, dict[str, int]]:
    """Return the clicks of a fixed bid with one budget for all days, a share of what they really cost."""
    found = {}
    for budget, share in BUDGETS.items():
        bought = dict.fromkeys([each.period for each in campaigns], 0.0)
        for each in campaigns:
            past = [(each.past.price, each.past.happened, each.past.weight)]
            bid = best_fixed_bid(past, share * each.past.cost * each.past.days, FIXED_BIDS)
            price, happened = (
                np.concatenate([getattr(day, name) for day in each.days]) for name in ("price", "happened")
            )
            money = share * float(price.sum())
            bought[each.period] += clicks_of_fixed_bid(price, happened, np.ones(len(price)), money, bid)
        found[budget] = {"all": int(sum(bought.values()))} | {month: int(n) for month, n in bought.items()}
    return found
