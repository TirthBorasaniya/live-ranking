"""Corrects the level of predictions while their outcomes come in.

A model learns how the chances of rows differ, but the overall level moves from day to day. For each group
of rows, the events that happened are compared with those that were predicted, and the next predictions are
raised or lowered by the same factor.
"""

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from live_ranking.learning.facts import Floats


@dataclass(frozen=True, slots=True)
class Rule:
    """How fast the level follows the outcomes.

    ``prior`` predicted events speak for leaving the level as it is. Outcomes lose half of their weight in
    every half-life. They are counted ``delay_us`` after the prediction, whether the event happened or not,
    because counting events as soon as they happen and the others later would raise the level.
    """

    prior: float
    half_life_us: int
    delay_us: int
    step_us: int


class Level:
    """The level of one group. Outcomes change it from the next step on."""

    def __init__(self, rule: Rule) -> None:
        self._rule = rule
        self._fade = 0.5 ** (rule.step_us / rule.half_life_us)
        self._step: int | None = None
        self._counted = np.zeros(2)
        self._new = np.zeros(2)

    def add(self, now_us: int, predicted: float, happened: float) -> None:
        """Count outcomes at the moment when their delay is over. Moments must not go back."""
        self._move(now_us)
        self._new += (predicted, happened)

    def shift(self, now_us: int) -> float:
        """Return what to add to the log-odds of a prediction that is made now."""
        self._move(now_us)
        predicted, happened = self._counted + self._rule.prior
        return float(np.log(happened / predicted))

    def _move(self, now_us: int) -> None:
        step = now_us // self._rule.step_us
        if self._step is None:
            self._step = step
        if step < self._step:
            raise ValueError("the time went back")
        if step > self._step:
            self._counted = (self._counted + self._new) * self._fade ** (step - self._step)
            self._new = np.zeros(2)
            self._step = step


def correct(
    log_odds: Floats, happened: Floats, time_us: NDArray[np.int64], groups: NDArray[np.int64], rule: Rule
) -> Floats:
    """Correct every prediction with what was known at its time, as ``Level`` would have done it live."""
    corrected, chance = log_odds.copy(), 1 / (1 + np.exp(-log_odds))
    for group in np.unique(groups):
        rows = np.flatnonzero(groups == group)
        made = time_us[rows] // rule.step_us
        counted = (time_us[rows] + rule.delay_us) // rule.step_us
        first, steps = made.min(), int(made.max() - made.min()) + 1
        in_time = counted < first + steps
        sums = [
            np.bincount(counted[in_time] - first, amount[rows][in_time], steps)
            for amount in (chance, happened)
        ]
        level, shifts = Level(rule), np.zeros(steps)
        for step in range(steps):
            now_us = int(first + step) * rule.step_us
            shifts[step] = level.shift(now_us)
            level.add(now_us, sums[0][step], sums[1][step])
        corrected[rows] += shifts[made - first]
    return corrected
