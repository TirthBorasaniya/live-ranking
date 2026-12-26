"""The replay of whole days against a bidder that sees one request at a time."""

from dataclasses import replace

import numpy as np
import pytest

from ad_bidding.bidder import Bidder
from ad_bidding.bids import Pace, PriceEvidence, Strategy, spending_factor
from ad_bidding.dataset import AHEAD_US
from ad_bidding.replay import Bought, Day, replay
from live_ranking.learning.calibration import Rule
from tests.auctions import HOUR_US, day

RULE = Rule(prior=5, half_life_us=12 * HOUR_US, delay_us=2 * HOUR_US, step_us=600_000_000)
STRATEGIES = {
    "fixed": Strategy(60, fixed=True),
    "linear": Strategy(1500),
    "paced": Strategy(1000, pace=Pace(2500)),
    "corrected": Strategy(3000, pace=Pace(3500, strength=2), evidence=PriceEvidence(0.23, 0.35)),
}


def money(each: Day, share: float) -> float:
    return share * float(each.price.sum())


def one_by_one(days: list[Day], budget: float, strategy: Strategy) -> list[Bought]:
    """What a live bidder would buy."""
    bidder, results = Bidder(strategy, RULE, budget, AHEAD_US), []
    for each in days:
        ads = np.zeros(len(each.price), bool)
        for place in range(len(each.price)):
            now_us, log_odds, price = int(each.time_us[place]), each.log_odds[place], each.price[place]
            if bidder.bid(now_us, log_odds) > price:
                name = f"{each.start_us}-{place}"
                bidder.won(now_us, name, log_odds, price)
                if each.in_time[place]:
                    bidder.clicked(name)
                ads[place] = True
        results.append(Bought(ads, np.zeros(0)))
    return results


@pytest.mark.parametrize("name", STRATEGIES)
@pytest.mark.parametrize("share", [0.5, 0.05])
def test_the_replay_buys_what_a_live_bidder_would_buy(name: str, share: float) -> None:
    days = [day(1), day(2)]
    budget, strategy = money(days[0], share), STRATEGIES[name]
    for quick, plain, each in zip(
        replay(days, budget, strategy, RULE), one_by_one(days, budget, strategy), days, strict=True
    ):
        assert 0 < quick.ads.sum() < len(quick.ads)
        assert (quick.ads == plain.ads).all()
        assert each.price[quick.ads].sum() < budget


def test_a_late_click_changes_nothing() -> None:
    """The ad has counted as one without a click, two hours after it was bought."""
    bids = []
    for late in (False, True):
        bidder = Bidder(Strategy(1000), RULE, 10_000, AHEAD_US)
        bidder.won(0, "ad", 0.0, 1)
        bidder.bid(3 * HOUR_US, 0.0)
        if late:
            bidder.clicked("ad")
        bids.append([bidder.bid(hour * HOUR_US, 0.0) for hour in (4, 6, 8)])
    assert bids[0] == bids[1]


def test_a_pace_corrects_a_wrong_start() -> None:
    """The start is half or twice as high as it should be. The pace still spends the money, until evening."""
    each = day(3, 20_000, error=1.0)
    budget, requests = money(each, 0.2), len(each.price)
    chance = 1 / (1 + np.exp(-each.log_odds))
    right = spending_factor(chance, each.price, np.ones(requests), 0.2)
    pace, afternoon = Pace(requests, strength=2), requests * 2 // 3
    for start in (right / 2, 2 * right):
        unpaced = replay([each], budget, Strategy(start), RULE)[0]
        paced = replay([each], budget, Strategy(start, pace=pace), RULE)[0]
        assert each.happened[paced.ads].sum() > 1.1 * each.happened[unpaced.ads].sum()
        assert each.price[paced.ads].sum() > 0.9 * budget
    early, evenly = (each.price[bought.ads][: bought.ads[:afternoon].sum()] for bought in (unpaced, paced))
    assert early.sum() > 0.99 * budget, "a factor that is too high spends everything in two thirds of the day"
    assert evenly.sum() < 0.85 * budget


def test_a_rush_does_not_spend_everything_at_once() -> None:
    """All requests of the day come within five minutes, and the first factor is twice what it should be."""
    each = day(7, 20_000, error=1.0)
    count = len(each.price)
    rush = replace(each, time_us=each.start_us + 10 * HOUR_US + np.arange(count) * 300_000_000 // count)
    right = spending_factor(1 / (1 + np.exp(-rush.log_odds)), rush.price, np.ones(count), 0.2)
    budget, by_the_middle = money(rush, 0.2), {}
    for name, pace in (("paced", Pace(count, strength=2)), ("unpaced", None)):
        bought = replay([rush], budget, Strategy(2 * right, pace=pace), RULE)[0]
        by_the_middle[name] = (rush.price * bought.ads)[: count // 2].sum() / budget
    assert by_the_middle["paced"] < 0.8 < 0.95 < by_the_middle["unpaced"]


def test_a_strategy_learns_only_from_its_own_ads() -> None:
    each, strategy = day(4), STRATEGIES["linear"]
    budget = money(each, 0.3)
    before = replay([each], budget, strategy, RULE)[0].ads
    for changed, same in ((before, False), (~before, True)):
        in_time = np.where(changed, 1 - each.in_time, each.in_time)
        after = replay([replace(each, in_time=in_time)], budget, strategy, RULE)[0].ads
        assert (after == before).all() == same


def test_a_strategy_says_which_clicks_it_expects() -> None:
    """Before any outcome is known, these are the predictions, corrected for the price that was paid."""
    each, strategy = day(8), STRATEGIES["corrected"]
    bought = replay([each], money(each, 0.5), strategy, RULE)[0]
    early = bought.ads & (each.time_us < each.time_us[0] + RULE.delay_us)
    assert strategy.evidence is not None
    predicted = strategy.evidence.factor(each.price) / (1 + np.exp(-each.log_odds))
    assert early.sum() > 50
    assert bought.expected[early] == pytest.approx(predicted[early])
    assert not bought.expected[~bought.ads].any()


def test_the_level_follows_the_clicks_on_bought_ads() -> None:
    """The model predicts half of the clicks. After a day, the strategy expects nearly the right number."""
    days = [day(5, 60_000), day(6, 60_000)]
    second = replay(days, money(days[0], 0.5), Strategy(3000, pace=Pace(50_000)), RULE)[1]
    assert second.expected.sum() / days[1].happened[second.ads].sum() == pytest.approx(0.95, abs=0.1)
