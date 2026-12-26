"""The level of the predictions must follow the outcomes, and must never know them too early."""

import numpy as np
import pytest
from numpy.typing import NDArray

from live_ranking.learning.calibration import Level, Rule, correct
from live_ranking.learning.facts import Floats

MINUTE, HOUR = 60_000_000, 3_600_000_000
RULE = Rule(prior=20, half_life_us=6 * HOUR, delay_us=2 * HOUR, step_us=10 * MINUTE)


def plain(log_odds: Floats, happened: Floats, time_us: NDArray[np.int64], row: int, rule: Rule) -> float:
    """The rule written down for one prediction. All rows belong to the same group."""
    step = time_us[row] // rule.step_us
    predicted = actual = rule.prior
    for other in range(len(time_us)):
        counted = (time_us[other] + rule.delay_us) // rule.step_us
        if counted < step:
            weight = 0.5 ** ((step - counted) * rule.step_us / rule.half_life_us)
            predicted += weight / (1 + np.exp(-log_odds[other]))
            actual += weight * happened[other]
    return float(log_odds[row] + np.log(actual / predicted))


def made_up(
    count: int, seed: int = 1, factor: float = 1.0, highest: float = 0.1
) -> tuple[Floats, Floats, NDArray[np.int64]]:
    random = np.random.default_rng(seed)
    time_us = np.sort(random.integers(100 * HOUR, 148 * HOUR, count))
    chance = random.uniform(highest / 10, highest, count)
    happened = (random.random(count) < factor * chance).astype(np.float64)
    return np.log(chance / (1 - chance)), happened, time_us


def test_every_prediction_follows_the_rule() -> None:
    log_odds, happened, time_us = made_up(600)
    corrected = correct(log_odds, happened, time_us, np.zeros(600, np.int64), RULE)
    expected = [plain(log_odds, happened, time_us, row, RULE) for row in range(600)]
    assert corrected == pytest.approx(expected, abs=1e-12)


def test_nothing_later_than_the_delay_changes_a_prediction() -> None:
    log_odds, happened, time_us = made_up(600)
    groups = np.zeros(600, np.int64)
    before = correct(log_odds, happened, time_us, groups, RULE)
    for row in (100, 300, 500):
        changed = np.where(time_us > time_us[row] - RULE.delay_us, 1 - happened, happened)
        assert correct(log_odds, changed, time_us, groups, RULE)[row] == before[row]


def test_a_wrong_level_is_found_and_a_right_one_is_kept() -> None:
    for factor in (0.5, 1.0, 2.0):
        log_odds, happened, time_us = made_up(1_000_000, factor=factor, highest=0.01)
        corrected = correct(log_odds, happened, time_us, np.zeros(len(time_us), np.int64), RULE)
        late = time_us > 120 * HOUR
        assert (1 / (1 + np.exp(-corrected[late]))).sum() / happened[late].sum() == pytest.approx(1, abs=0.03)


def test_groups_do_not_disturb_each_other() -> None:
    one, other = made_up(300, seed=1), made_up(300, seed=2, factor=3)
    log_odds, happened, time_us = (np.concatenate(pair) for pair in zip(one, other, strict=True))
    together = correct(log_odds, happened, time_us, np.repeat([7, 9], 300), RULE)
    alone = [correct(*rows, np.zeros(300, np.int64), RULE) for rows in (one, other)]
    assert together == pytest.approx(np.concatenate(alone))


def test_the_live_level_waits_for_the_next_step() -> None:
    level = Level(RULE)
    assert level.shift(HOUR) == 0
    level.add(HOUR + 1, predicted=20, happened=60)
    assert level.shift(HOUR + 2) == 0, "still the same step"
    fade = 0.5 ** (1 / 36)
    assert level.shift(HOUR + 10 * MINUTE) == pytest.approx(np.log((20 + 60 * fade) / (20 + 20 * fade)))
    assert level.shift(1000 * HOUR) == pytest.approx(0), "old outcomes are forgotten"
    with pytest.raises(ValueError, match="went back"):
        level.shift(HOUR)
