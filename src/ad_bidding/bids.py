"""How much to bid, and how fast to spend.

A bid is the chance of a click times a factor, the worth of a click in units of the price. In auctions where
the winner pays the second-highest bid, this comes close to the most clicks that the budget can buy, if the
chances are right and a single ad costs little (https://arxiv.org/abs/1810.10661). The best factor is the one
that spends the budget exactly by the end of the day. It is only known afterwards. So the factor starts with
what would have spent the budget on earlier days, and moves when money goes too fast or too slowly.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np

from live_ranking.learning.facts import Floats

# How often money and requests are compared, on a day with the usual number of requests.
CHECKS: Final = 1000
# So many of the usual requests are always expected, also on days that have more of them.
_STILL_TO_COME: Final = 0.02


@dataclass(frozen=True, slots=True)
class PriceEvidence:
    """What the price says about a click that the model does not know.

    Other bidders know things about a viewer, too. An ad that nobody else wants is clicked less often than
    predicted, and an expensive one more often. The predicted chance has to be multiplied by
    ``scale * price**power``. The power is less than 1.
    """

    power: float
    scale: float

    def factor(self, price: Floats) -> Floats:
        """Return by how much the chance of a click has to be multiplied for ads with these prices."""
        factor: Floats = self.scale * np.maximum(price, 1) ** self.power
        return factor

    def bids(self, worth: Floats) -> Floats:
        """Return the highest price at which each ad is still worth its price.

        ``worth`` is the usual bid, the factor times the predicted chance. The result solves
        bid = worth * factor(bid).
        """
        bids: Floats = (worth * self.scale) ** (1 / (1 - self.power))
        return bids


@dataclass(frozen=True, slots=True)
class Pace:
    """Compares the money that is left with the requests that are still to come.

    Requests are counted, not hours: a campaign may start and stop at any time. ``requests`` is their usual
    number per day. If 10% more money is left than requests, bids rise by 10%, to the power of ``strength``.
    They never rise or fall by more than ``limit`` times.
    """

    requests: float
    strength: float = 1.0
    limit: float = 4.0

    @property
    def every(self) -> int:
        """After how many requests the factor changes. A sudden rush of requests must not spend everything."""
        return max(round(self.requests / CHECKS), 1)

    def factor(self, seen: int, spent: float) -> float:
        """Return what to multiply bids with, after ``seen`` requests and ``spent`` of the budget."""
        to_come = max(1 - seen / self.requests, _STILL_TO_COME)
        ratio = max(1 - spent, 0) / to_come
        return float(min(max(ratio**self.strength, 1 / self.limit), self.limit))


@dataclass(frozen=True, slots=True)
class Strategy:
    """How to bid for one campaign with one budget.

    ``start`` is the factor for the chance of a click, or the bid itself if it is ``fixed``.
    """

    start: float
    pace: Pace | None = None
    evidence: PriceEvidence | None = None
    fixed: bool = False

    def factor(self, seen: int, spent: float) -> float:
        return self.start * self.pace.factor(seen, spent) if self.pace else self.start

    def bids(self, factor: float, chance: Floats) -> Floats:
        if self.fixed:
            return np.full_like(chance, factor)
        return self.evidence.bids(factor * chance) if self.evidence else factor * chance


def spending_factor(worth: Floats, price: Floats, weight: Floats, share: float) -> float:
    """Return the factor that would have spent a share of what the ads cost.

    ``worth`` is the bid of each ad for the factor 1. The ads that need the lowest factor are bought first.
    For the first one that no longer fits, the bid is as high as the price, and that is not enough.
    """
    needed = price / worth
    order = np.argsort(needed, kind="stable")
    paid = np.cumsum((weight * price)[order])
    fits = int(np.searchsorted(paid, share * paid[-1], side="right"))
    return float(needed[order][fits]) if fits < len(order) else math.inf


def best_fixed_bid(
    days: Sequence[tuple[Floats, Floats, Floats]], budget: float, bids: Sequence[float]
) -> float:
    """Return the fixed bid that bought the most clicks on some days, with the same budget for each.

    A day has the prices of its ads, their clicks and their weights, in the order of time.
    """
    clicks = [sum(clicks_of_fixed_bid(*day, budget, bid) for day in days) for bid in bids]
    return bids[int(np.argmax(clicks))]


def clicks_of_fixed_bid(price: Floats, happened: Floats, weight: Floats, budget: float, bid: float) -> float:
    """Return how many clicks a fixed bid buys until the budget is spent, among ads in the order of time."""
    won = np.flatnonzero(price < bid)
    in_budget = won[np.cumsum((weight * price)[won]) <= budget]
    return float((weight * happened)[in_budget].sum())
