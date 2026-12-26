"""Measures against their plain definitions, and intervals against repeated experiments."""

import numpy as np
import pytest

from live_ranking.learning.measures import interval, losses, places, slope, unexplained


def test_the_loss_is_the_surprise_about_what_happened() -> None:
    log_odds = np.array([0.0, 2.0, -40.0, 800.0])
    chance = 1 / (1 + np.exp(-2.0))
    assert losses(log_odds, np.array([1.0, 0, 0, 1])) == pytest.approx([np.log(2), -np.log(1 - chance), 0, 0])


def test_places_compare_every_event_with_every_other_row() -> None:
    random = np.random.default_rng(3)
    scores = random.integers(0, 8, 300) / 2.0
    happened = (random.random(300) < 0.1).astype(np.float64)
    events, others = scores[happened == 1], scores[happened == 0]
    plain = [np.mean((others < event) + 0.5 * (others == event)) for event in events]
    assert places(scores, happened) == pytest.approx(plain)


def test_the_interval_holds_the_truth_as_often_as_it_says() -> None:
    """People differ, and each has several rows. Resampling rows instead of people would be too sure."""
    random, truth, people, covered, too_sure = np.random.default_rng(5), 0.1, 400, 0, 0
    for seed in range(200):
        rate = random.beta(0.5, 4.5, people)
        rows = random.integers(1, 20, people)
        events = random.binomial(rows, rate)
        parts = np.column_stack([events, rows]).astype(np.float64)
        low, high = interval(parts, lambda sums: sums[:, 0] / sums[:, 1], rounds=300, seed=seed)
        covered += low <= truth <= high
        spread = 1.96 * np.sqrt(truth * (1 - truth) / rows.sum())
        too_sure += abs(events.sum() / rows.sum() - truth) <= spread
    assert 0.90 <= covered / 200 <= 0.99
    assert too_sure / 200 < 0.75


@pytest.mark.parametrize("stretched", [0.5, 1.0, 2.0])
def test_the_slope_says_how_much_a_model_exaggerates(stretched: float) -> None:
    random = np.random.default_rng(6)
    log_odds = random.normal(-3, 1, 200_000)
    happened = (random.random(200_000) < 1 / (1 + np.exp(-log_odds))).astype(np.float64)
    found, error = slope(-3 + stretched * (log_odds + 3), happened)
    assert abs(found - 1 / stretched) < 3 * error < 0.1


def test_a_number_that_the_model_does_not_know_explains_the_rest() -> None:
    random = np.random.default_rng(7)
    log_odds, number = random.normal(-3, 1, 200_000), random.normal(4, 1, 200_000)
    truth = log_odds - 0.9 + 0.2 * number
    happened = (random.random(200_000) < 1 / (1 + np.exp(-truth))).astype(np.float64)
    missing, errors = unexplained(number, log_odds, happened)
    assert (np.abs(missing - (-0.9, 0.2)) < 3 * errors).all()
    assert (errors < (0.06, 0.02)).all()
