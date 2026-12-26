"""How good predictions are, and how sure that is."""

from collections.abc import Callable

import numpy as np

from live_ranking.learning.facts import Floats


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


def interval(
    parts: Floats, statistic: Callable[[Floats], Floats], *, rounds: int = 2000, seed: int = 1
) -> tuple[float, float]:
    """Return the 95% interval of a statistic that is computed from sums.

    ``parts`` has one row per group of people and one column per sum. People are drawn again in groups,
    because rows of the same person are not independent. ``statistic`` gets one row of total sums per round.
    """
    groups = len(parts)
    drawn = np.random.default_rng(seed).multinomial(groups, np.full(groups, 1 / groups), rounds)
    low, high = np.quantile(statistic(drawn @ parts), [0.025, 0.975])
    return float(low), float(high)


def slope(log_odds: Floats, happened: Floats) -> tuple[float, float]:
    """Return how much the differences between rows have to be stretched to be right, and its standard error.

    A model that exaggerates has a slope below 1, and one that is too careful a slope above 1.
    """
    middle = log_odds.mean()
    rows = np.column_stack([np.ones(len(log_odds)), log_odds - middle])
    line = np.array([middle, 1.0])
    for _ in range(25):
        chance = 1 / (1 + np.exp(-(rows @ line)))
        spread = (rows * (chance * (1 - chance))[:, None]).T @ rows
        step = np.linalg.solve(spread, rows.T @ (chance - happened))
        line -= step
        if np.abs(step).max() < 1e-9:
            break
    return float(line[1]), float(np.sqrt(np.linalg.inv(spread)[1, 1]))
