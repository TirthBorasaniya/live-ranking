"""How good predictions are, and how sure that is."""

from collections.abc import Callable, Sequence
from functools import lru_cache, partial
from typing import Any, Final

import numpy as np
from numpy.typing import NDArray

from live_ranking.learning.facts import Floats

type Ints = NDArray[np.int64]
# People are drawn again in this many groups. Each person belongs to one of them.
GROUPS: Final = 1000


def losses(log_odds: Floats, happened: Floats) -> Floats:
    """Return the log loss of every prediction."""
    return np.logaddexp(0, log_odds) - happened * log_odds


def places(log_odds: Floats, happened: Floats) -> Floats:
    """Return for each event the share of the rows without one that have a lower score. Ties count half.

    The average is the area under the ROC curve: how often an event scores higher than a row without one.
    """
    others = np.sort(log_odds[happened == 0])
    events = log_odds[happened == 1]
    below, up_to = np.searchsorted(others, events, "left"), np.searchsorted(others, events, "right")
    share: Floats = (below + up_to) / (2 * len(others))
    return share


def recall(answers: Ints, case: Ints, place: Ints, *, first: int) -> Floats:
    """Return for each case the share of its right answers that are among the ``first`` places of a list.

    ``answers`` has the number of right answers of each case, and ``case`` and ``place`` one row for each of
    them that is in the list. Cases count from 0, places from 1.
    """
    share: Floats = np.bincount(case[place <= first], minlength=len(answers)) / answers
    return share


def ndcg(answers: Ints, case: Ints, place: Ints, *, first: int) -> Floats:
    """Return for each case how early a list has the right answers, from 0 to 1.

    An answer at place n counts 1 / log2(n + 1), if n is among the ``first`` places. The sum is divided by
    that of a list which begins with the right answers. The arguments are those of ``recall``.
    """
    worth, early = 1 / np.log2(np.arange(first) + 2), place <= first
    found = np.bincount(case[early], worth[place[early] - 1], len(answers))
    best: Floats = np.cumsum(worth)[np.minimum(answers, first) - 1]
    return found / best


def interval(
    parts: Floats, statistic: Callable[[Floats], Floats], *, rounds: int = 2000, seed: int = 1
) -> tuple[float, float]:
    """Return the 95% interval of a statistic that is computed from sums.

    ``parts`` has one row per group of people and one column per sum. People are drawn again in groups,
    because rows of the same person are not independent. ``statistic`` gets one row of total sums per round.
    """
    low, high = np.quantile(statistic(_drawn(len(parts), rounds, seed) @ parts), [0.025, 0.975])
    return float(low), float(high)


@lru_cache(maxsize=1)
def _drawn(groups: int, rounds: int, seed: int) -> Floats:
    """Return how often each group was drawn in each round."""
    random = np.random.default_rng(seed)
    return random.multinomial(groups, np.full(groups, 1 / groups), rounds).astype(np.float64)


def by_people(people: Ints, *values: Floats) -> Floats:
    """Add values up for each group of people, with one column for each kind of value."""
    return np.column_stack([np.bincount(people, each, GROUPS) for each in values])


def with_interval(sums: Floats, statistic: Callable[[Floats], Floats]) -> dict[str, float]:
    low, high = interval(sums, statistic)
    return {"value": float(statistic(sums.sum(axis=0, keepdims=True))[0]), "low": low, "high": high}


def ratio(sums: Floats, part: int, whole: int) -> Floats:
    share: Floats = sums[:, part] / sums[:, whole]
    return share


def saved(sums: Floats, simpler: int, other: int) -> Floats:
    """How much smaller the loss of a model is than that of a simpler one, as a share of the first model's."""
    less: Floats = (sums[:, simpler] - sums[:, other]) / sums[:, 0]
    return less


def gained(sums: Floats, simpler: int, other: int) -> Floats:
    """How much larger a sum is than that of something simpler, as a share. A sum below one counts as one."""
    simple = np.maximum(sums[:, simpler], 1)
    more: Floats = (sums[:, other] - simple) / simple
    return more


def choose(
    names: Sequence[str], sums: Floats, gain: Callable[..., Floats] = saved, what: str = "model"
) -> tuple[str, list[dict[str, Any]]]:
    """Go from the simplest model to the most complex, and move on only if the next is better beyond chance.

    ``sums`` has one row per group of people and one column per model, usually with its loss. ``gain`` says
    how much better one column is than a simpler one.
    """
    current, steps = 0, []
    for other in range(1, len(names)):
        better = with_interval(sums, partial(gain, simpler=current, other=other))
        replaces = better["low"] > 0
        steps.append({what: names[other], "than": names[current], "better_by": better, "replaces": replaces})
        current = other if replaces else current
    return names[current], steps


def slope(log_odds: Floats, happened: Floats) -> tuple[float, float]:
    """Return how much the differences between rows have to be stretched to be right, and its standard error.

    A model that exaggerates has a slope below 1, and one that is too careful a slope above 1.
    """
    missing, errors = unexplained(log_odds - log_odds.mean(), log_odds, happened)
    return 1 + float(missing[1]), float(errors[1])


def unexplained(column: Floats, log_odds: Floats, happened: Floats) -> tuple[Floats, Floats]:
    """Return what a number says about the events that the predictions miss.

    The result has a constant and the weight of the number, to be added to the log-odds, and the standard
    error of both.
    """
    rows, missing = np.column_stack([np.ones(len(column)), column]), np.zeros(2)
    for _ in range(25):
        chance = 1 / (1 + np.exp(-(log_odds + rows @ missing)))
        spread = (rows * (chance * (1 - chance))[:, None]).T @ rows
        step = np.linalg.solve(spread, rows.T @ (chance - happened))
        missing -= step
        if np.abs(step).max() < 1e-9:
            break
    return missing, np.sqrt(np.diag(np.linalg.inv(spread)))
