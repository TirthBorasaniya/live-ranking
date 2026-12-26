"""Replays days of auctions against their recorded prices.

A bid wins an ad if it is higher than what the ad really cost, and pays that price. The logs only have ads
that were bought at the time, so no bid can win anything else, however high it is. The budget is the same for
every day and is never exceeded. A strategy learns only from the ads that it buys itself.

The replay takes the requests in blocks, in which neither the factor nor the level of the predictions changes.
``bidder.Bidder`` does the same for one request at a time.
"""

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Final

import numpy as np
from numpy.typing import NDArray

from ad_bidding.bids import Strategy
from live_ranking.learning.calibration import Level, Rule
from live_ranking.learning.facts import Floats

DAY_US: Final = 86_400_000_000


@dataclass(frozen=True, slots=True)
class Day:
    """The ads of one campaign on one day, in their order. ``start_us`` is midnight."""

    start_us: int
    time_us: NDArray[np.int64]
    price: Floats
    log_odds: Floats
    happened: Floats
    in_time: Floats


@dataclass(frozen=True, slots=True)
class Bought:
    """Which ads a strategy bought on one day, and the chance of a click that it saw in each of them."""

    ads: NDArray[np.bool_]
    expected: Floats


def replay(days: Sequence[Day], budget: float, strategy: Strategy, rule: Rule) -> list[Bought]:
    """Bid for all ads of some days in a row, with the same budget for each day."""
    level, waiting, results = Level(rule), deque[tuple[int, float, float]](), []
    for day in days:
        spent, ads, expected = 0.0, np.zeros(len(day.price), bool), np.zeros(len(day.price))
        for rows in _blocks(day, strategy, rule):
            now_us = int(day.time_us[rows.start])
            while waiting and waiting[0][0] <= now_us:
                level.add(*waiting.popleft())
            price, log_odds = day.price[rows], day.log_odds[rows]
            chance = _chance(log_odds + level.shift(now_us))
            bids = strategy.bids(strategy.factor(rows.start, spent / budget), chance)
            won = _affordable(bids, price, budget - spent)
            evidence = strategy.evidence.factor(price) if strategy.evidence else np.ones(len(price))
            ads[rows], expected[rows] = won, np.where(won, chance * evidence, 0)
            spent += float(price[won].sum())
            # The level is the error of the model itself, so it is measured without the level.
            predicted = float((_chance(log_odds) * evidence)[won].sum())
            waiting.append((now_us + rule.delay_us, predicted, float(day.in_time[rows][won].sum())))
        results.append(Bought(ads, expected))
    return results


def _blocks(day: Day, strategy: Strategy, rule: Rule) -> list[slice]:
    """Cut the requests where the level may change, and where the pace compares money and requests."""
    steps = np.arange(day.start_us // rule.step_us * rule.step_us, day.start_us + DAY_US, rule.step_us)
    checks = np.arange(0, len(day.price), strategy.pace.every if strategy.pace else len(day.price))
    places = np.unique([*np.searchsorted(day.time_us, steps), *checks, len(day.price)]).tolist()
    return [slice(start, end) for start, end in pairwise(places)]


def _chance(log_odds: Floats) -> Floats:
    chance: Floats = 1 / (1 + np.exp(-log_odds))
    return chance


def _affordable(bids: Floats, price: Floats, left: float) -> NDArray[np.bool_]:
    """Return which ads are won. No bid is higher than what is left of the budget at its moment."""
    won: NDArray[np.bool_] = bids > price
    if price[won].sum() < left:
        return won
    for ad in np.flatnonzero(won):
        won[ad] = price[ad] < left
        left -= price[ad] if won[ad] else 0
    return won
