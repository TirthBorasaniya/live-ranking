"""The rules for bids and pacing, one by one."""

import numpy as np
import pytest

from ad_bidding.bids import Pace, PriceEvidence, Strategy, best_fixed_bid, spending_factor

EVIDENCE = PriceEvidence(power=0.25, scale=100**-0.25)


def test_a_corrected_bid_is_the_highest_price_that_is_worth_it() -> None:
    """At the price z, an ad is worth the usual bid times what z says. Up to the bid, that is more than z."""
    prices, worth = np.arange(1, 1000) / 2, np.array([3.0, 40, 100, 260])
    for each, bid in zip(worth, EVIDENCE.bids(worth), strict=True):
        assert ((each * EVIDENCE.factor(prices) > prices) == (prices < bid)).all()
    low, same, high = EVIDENCE.bids(np.array([20.0, 100, 300]))
    assert low < 20 < 300 < high
    assert same == pytest.approx(100), "at this price the model is right"


def test_bids_follow_the_money_that_is_left() -> None:
    pace = Pace(requests=1000, limit=4)
    assert pace.factor(0, 0.0) == 1
    assert pace.factor(500, 0.5) == 1
    assert pace.factor(500, 0.45) == pytest.approx(1.1), "10% more money than requests are left"
    assert pace.factor(500, 0.55) == pytest.approx(0.9)
    assert (pace.factor(900, 0.0), pace.factor(100, 0.99)) == (4, 0.25)
    assert pace.factor(3000, 0.99) == pytest.approx(0.5), "a few more requests are always expected"
    assert pace.factor(500, 1.0) == 0.25
    assert Pace(1000, strength=2).factor(500, 0.45) == pytest.approx(1.21)


def test_strategies_differ_only_in_what_they_are_given() -> None:
    chance = np.array([0.001, 0.002])
    fixed, linear = Strategy(30, fixed=True), Strategy(50_000)
    paced, corrected = Strategy(50_000, pace=Pace(1000)), Strategy(50_000, evidence=EVIDENCE)
    assert fixed.bids(30, chance).tolist() == [30, 30]
    assert linear.bids(50_000, chance).tolist() == [50, 100]
    assert corrected.bids(50_000, chance).tolist() == EVIDENCE.bids(np.array([50.0, 100])).tolist()
    assert linear.factor(500, 0.9) == 50_000, "without a pace the money does not matter"
    assert paced.factor(500, 0.45) == pytest.approx(55_000)


def test_the_spending_factor_buys_the_wanted_share() -> None:
    random = np.random.default_rng(1)
    price = random.integers(0, 300, 5000).astype(np.float64)
    worth = random.lognormal(-7, 1, 5000)
    weight = np.where(worth > np.median(worth), 1.0, 10.0)
    for share in (0.03, 0.5):
        factor = spending_factor(worth, price, weight, share)
        spent = (weight * price)[factor * worth > price].sum() / (weight * price).sum()
        assert spent == pytest.approx(share, abs=0.001)
    assert spending_factor(worth, price, weight, 1.0) == np.inf, "all ads fit"


def test_the_best_fixed_bid_is_found_by_trying() -> None:
    """Cheap ads are never clicked. A high bid buys good ads, but the money is gone after four of them."""
    price = np.array([10.0, 50, 100, 10, 50, 100, 10, 50, 100, 10, 50, 100])
    happened, once = np.array([0.0, 1, 0, 0, 1, 0, 0, 1, 0, 0, 1, 0]), np.ones(12)
    assert best_fixed_bid([(price, happened, once)] * 2, budget=240, bids=(5, 20, 60, 120)) == 60


def test_an_ad_that_stands_for_ten_costs_ten_times_as_much() -> None:
    """If the ten cheap ads of a row were one, there would be money for the expensive ad as well."""
    price, weight = np.array([10.0, 12, 150] * 4), np.array([10.0, 1, 1] * 4)
    happened = np.array([0.0, 1, 1] * 4)
    assert best_fixed_bid([(price, happened, weight)], budget=460, bids=(20, 160)) == 20
    assert best_fixed_bid([(price, happened, np.ones(12))], budget=460, bids=(20, 160)) == 160
