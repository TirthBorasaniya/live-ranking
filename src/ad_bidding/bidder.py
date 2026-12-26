"""Bids for one request at a time, by the same rules as ``replay``."""

import math
from collections import OrderedDict

import numpy as np

from ad_bidding.bids import Strategy
from ad_bidding.replay import DAY_US
from live_ranking.learning.calibration import Level, Rule


class Bidder:
    """The state of one campaign with a budget for every day.

    Requests and purchases come in the order of their time. If one overtakes another on its way, the later
    moment counts for both.
    """

    def __init__(self, strategy: Strategy, rule: Rule, budget: float, ahead_us: int) -> None:
        """``ahead_us`` says how far the local time is ahead of UTC. The budget starts anew at midnight."""
        self._strategy, self._rule, self._budget, self._ahead_us = strategy, rule, budget, ahead_us
        self._level = Level(rule)
        # Bought ads whose outcome does not count yet: when it will, the predicted click and the real one.
        self._waiting: OrderedDict[str, tuple[int, float, float]] = OrderedDict()
        self._now_us = self._step = self._day = -1
        self._factor = self._shift = 0.0
        self._seen = 0
        self._every = strategy.pace.every if strategy.pace else None
        self.spent = 0.0

    def bid(self, now_us: int, log_odds: float) -> float:
        """Return the bid for an ad whose click has these log-odds according to the model."""
        self._move(now_us)
        self._seen += 1
        bid = float(self._strategy.bids(self._factor, np.array(_chance(log_odds + self._shift))))
        return min(bid, self._budget - self.spent)

    def won(self, now_us: int, ad: str, log_odds: float, price: float) -> None:
        """Pay for an ad. Its outcome counts after the delay, clicked or not."""
        self._now_us = max(self._now_us, now_us)
        self.spent += price
        predicted = _chance(log_odds)
        if self._strategy.evidence:
            predicted *= float(self._strategy.evidence.factor(np.array(price)))
        self._waiting[ad] = (self._now_us + self._rule.delay_us, predicted, 0.0)

    def clicked(self, ad: str) -> None:
        """Note a click. If the outcome of the ad has counted already, it changes nothing."""
        if ad in self._waiting:
            self._waiting[ad] = (*self._waiting[ad][:2], 1.0)

    def _move(self, now_us: int) -> None:
        """Look at outcomes and money where the level may change, and after every so many requests."""
        self._now_us = now_us = max(self._now_us, now_us)
        day, step = (now_us + self._ahead_us) // DAY_US, now_us // self._rule.step_us
        if day != self._day:
            self._day, self._seen, self.spent = day, 0, 0.0
        elif step == self._step and (self._every is None or self._seen % self._every):
            return
        self._step = step
        while self._waiting and next(iter(self._waiting.values()))[0] <= now_us:
            self._level.add(*self._waiting.popitem(last=False)[1])
        self._shift = self._level.shift(now_us)
        self._factor = self._strategy.factor(self._seen, self.spent / self._budget)


def _chance(log_odds: float) -> float:
    return 1 / (1 + math.exp(-log_odds))
