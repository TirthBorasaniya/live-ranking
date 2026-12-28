"""Measures against their plain definitions, and intervals against repeated experiments."""

import numpy as np
import pytest

from live_ranking.learning.facts import Floats
from live_ranking.learning.measures import (
    by_people,
    choose,
    interval,
    losses,
    ndcg,
    places,
    recall,
    slope,
    unexplained,
)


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


def test_recall_and_ndcg_follow_their_definitions() -> None:
    random = np.random.default_rng(9)
    lists = [list(random.permutation(40)[: random.integers(1, 40)]) for _ in range(200)]
    wanted = [set(random.permutation(40)[: random.integers(1, 12)]) for _ in lists]
    answers = np.array([len(each) for each in wanted])
    found = [
        (case, place)
        for case, posts in enumerate(lists)
        for place, post in enumerate(posts, start=1)
        if post in wanted[case]
    ]
    case, place = np.array(found).T[:, random.permutation(len(found))]
    for first in (1, 5, 30):
        shares, early = [], []
        for posts, right in zip(lists, wanted, strict=True):
            hits = [post in right for post in posts[:first]]
            best = sum(1 / np.log2(place + 1) for place in range(1, min(first, len(right)) + 1))
            shares.append(sum(hits) / len(right))
            early.append(sum(hit / np.log2(place + 1) for place, hit in enumerate(hits, start=1)) / best)
        assert recall(answers, case, place, first=first) == pytest.approx(shares)
        assert ndcg(answers, case, place, first=first) == pytest.approx(early)
    assert max(early) <= 1


def test_a_list_that_begins_with_all_answers_is_perfect() -> None:
    answers, case, place = np.array([2, 40, 1]), np.repeat([0, 1], [2, 40]), np.r_[1:3, 1:41]
    assert ndcg(answers, case, place, first=30).tolist() == pytest.approx([1, 1, 0])
    assert recall(answers, case, place, first=30).tolist() == [1, 0.75, 0]


def test_values_are_added_up_for_each_group_of_people() -> None:
    sums = by_people(np.array([3, 999, 3]), np.array([1.0, 2.0, 4.0]), np.ones(3))
    assert sums.shape == (1000, 2)
    assert sums[[0, 3, 999]].tolist() == [[0, 0], [5, 2], [2, 1]]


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


def people(better: Floats, seed: int = 1) -> Floats:
    """Losses of groups of viewers. ``better`` says how much each model saves compared with the first."""
    base = np.random.default_rng(seed).uniform(5, 15, 1000)
    noise = np.random.default_rng(seed + 1).normal(0, 1, (1000, len(better)))
    return np.column_stack([base, base[:, None] * (1 - better) + noise])


def test_a_complex_model_has_to_be_better_beyond_chance() -> None:
    names = ["average", "simple", "complex"]
    choice, steps = choose(names, people(np.array([0.05, 0.055])))
    assert steps[1]["better_by"]["low"] < 0 < steps[1]["better_by"]["value"]
    assert choice == "simple", "it could be chance"
    assert choose(names, people(np.array([0.05, 0.08])))[0] == "complex"
    assert choose(names, people(np.array([0.05, 0.02])))[0] == "simple"
    assert choose(names, people(np.array([-0.05, -0.02])))[0] == "average"
    _, steps = choose(names, people(np.array([-0.01, 0.05])))
    assert [(step["model"], step["than"], step["replaces"]) for step in steps] == [
        ("simple", "average", False),
        ("complex", "average", True),
    ]
