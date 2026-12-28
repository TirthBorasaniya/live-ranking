"""The comparison of strategies: what each may know, when it wins, and which gains the test will see."""

from dataclasses import replace
from datetime import date
from functools import partial
from pathlib import Path

import numpy as np
import pytest

from ad_bidding import bidding, clicks, protocol
from ad_bidding.bidding import BUDGETS, LIMIT, PACES, STILL, STRATEGIES, Campaign, Past, strategies
from ad_bidding.bids import Pace, PriceEvidence, Strategy, spending_factor
from ad_bidding.compare import MEASURED_DAYS, SETTINGS_DAYS
from ad_bidding.dataset import AHEAD_US, CAMPAIGNS, open_training
from ad_bidding.replay import DAY_US, Bought, Day, replay
from live_ranking.learning.measures import gained, with_interval
from tests.ad_logs import store_training_days
from tests.auctions import day

FIXED, LINEAR, PACED, CORRECTED = STRATEGIES


def campaign(
    name: str,
    period: str,
    first: int,
    days: int,
    *,
    informed: bool = True,
    power: float = 0,
    error: float = 1,
) -> Campaign:
    """A campaign with two days to learn from, and some to bid on. The model may know nothing."""

    def made(number: int) -> Day:
        each = day(number, 10_000, error=error, power=power)
        if informed:
            return each
        mixed = np.random.default_rng(number).permutation(each.log_odds)
        return Day(each.start_us, each.time_us, each.price, mixed, each.happened, each.in_time)

    before, after = [[made(first + n) for n in range(count)] for count in (2, 2 + days)]
    joined = {
        name: np.concatenate([getattr(each, name) for each in before])
        for name in ("price", "log_odds", "happened")
    }
    past = Past(
        np.concatenate([np.full(len(each.price), number) for number, each in enumerate(before)]),
        joined["price"],
        1 / (1 + np.exp(-joined["log_odds"])),
        joined["happened"],
        np.ones(len(joined["price"])),
    )
    people = tuple(
        np.random.default_rng(n).integers(0, 1000, len(each.price)) for n, each in enumerate(after[2:])
    )
    return Campaign(name, period, past, tuple(after[2:]), people)


@pytest.mark.parametrize("informed", [True, False])
def test_the_simplest_strategy_stays_unless_another_buys_more_clicks(informed: bool) -> None:
    first = [campaign("1458", "first", 10, 1, informed=informed)]
    names = {"June": ("1458", "3358"), "October": ("2259",)}
    measured = [
        campaign(name, period, 100 * number + 10 * place, 2, informed=informed)
        for number, (period, chosen) in enumerate(names.items(), 1)
        for place, name in enumerate(chosen)
    ]
    found = bidding.report(first, measured)
    assert (found["steps"][0]["strategy"], found["steps"][0]["than"]) == (LINEAR, FIXED)
    assert found["steps"][0]["replaces"] == informed
    assert (found["choice"] == FIXED) != informed, "a model that knows nothing does not help"
    main = found["comparison"]["1/8"]["all"]
    assert found["steps"][0]["better_by"] == main[LINEAR]["more_than"][FIXED]
    for budget, share in BUDGETS.items():
        by = found["comparison"][budget]
        for name in STRATEGIES:
            assert by["all"][name]["clicks"] == by["June"][name]["clicks"] + by["October"][name]["clicks"]
            assert by["all"][name]["clicks"] == sum(ways[name] for ways in by["clicks_by_campaign"].values())
            assert 0.3 < by["all"][name]["spent"] < 1
            spent = by["all"][name]["cost_per_click"] * 1000 * by["all"][name]["clicks"]
            money = share * sum(each.past.cost * len(each.days) for each in measured)
            assert spent == pytest.approx(money * by["all"][name]["spent"])
            for simpler, more in by["all"][name].get("more_than", {}).items():
                assert more["value"] == pytest.approx(
                    by["all"][name]["clicks"] / by["all"][simpler]["clicks"] - 1
                )
        one_ad_a_day = 300 * sum(len(each.days) for each in measured)
        best = by["all"][LIMIT]
        assert best["cost_per_click"] * 1000 * best["clicks"] < money + one_ad_a_day
        if informed:
            assert (
                by["all"][LIMIT]["clicks"] > 0.95 * by["all"][LINEAR]["clicks"] > by["all"][FIXED]["clicks"]
            )


def test_the_moving_level_corrects_the_expected_clicks() -> None:
    """Twice as many clicks happen as the model predicts, and it takes some hours to notice."""
    results = bidding.bid(campaign("1458", "June", 10, 3, error=2), (2.0, 4.0), PriceEvidence(0.0, 1.0))
    found = bidding._sum_up([each for each in results if each.budget == "1/2"])
    assert found[STILL]["expected_per_click"] == pytest.approx(0.5, abs=0.05)
    assert 0.7 < found[PACED]["expected_per_click"] < 1.05


def test_the_gap_compares_the_money_with_the_requests() -> None:
    """All money is spent on the first quarter of the requests, so on average 3/8 of it came too early."""
    one = campaign("1458", "June", 10, 1)
    offered = one.days[0]
    count = len(offered.price)
    even = replace(offered, price=np.full(count, one.past.cost / 8 / (count // 4)))
    first = np.arange(count) < count // 4
    found = bidding._count(replace(one, days=(even,)), "1/8", FIXED, [Bought(first, np.zeros(count))])
    assert found.sums[:, 1].sum() == pytest.approx(one.money("1/8"))
    assert found.gap == pytest.approx(3 / 8, abs=0.01)


def test_settings_come_from_the_first_days() -> None:
    first = [campaign("1458", "first", 10 * number, 3, power=0.4) for number in range(1, 5)]
    evidence, says = bidding._learn_evidence(first)
    assert abs(says["power"] - 0.4) < 3 * says["error"] < 0.2
    assert says["right_at"] == pytest.approx(100, rel=0.3)
    assert evidence.factor(np.array(says["right_at"])) == pytest.approx(1)
    assert 0 < says["loss_saved"] < 0.1
    pace, tried = bidding._choose_pace(first, evidence)
    assert [(each["strength"], each["limit"]) for each in tried] == list(PACES)
    best = max(tried, key=lambda each: sum(each["more_than_without"].values()))
    assert [each for each in tried if each["chosen"]] == [best]
    assert pace == (best["strength"], best["limit"])
    bought = {}
    for name, own_pace in (("without", None), ("with", Pace(first[0].past.requests, *PACES[0]))):
        bought[name] = 0.0
        for each in first:
            start = spending_factor(each.past.chance, each.past.price, each.past.weight, 1 / 8)
            own = own_pace and replace(own_pace, requests=each.past.requests)
            results = replay(each.days, each.past.cost / 8, Strategy(start, own), protocol.LEVEL)
            for offered, result in zip(each.days, results, strict=True):
                predicted = evidence.factor(offered.price) / (1 + np.exp(-offered.log_odds))
                bought[name] += predicted[result.ads].sum()
    assert tried[0]["more_than_without"]["1/8"] == pytest.approx(bought["with"] / bought["without"] - 1)


def test_a_strategy_starts_with_what_the_past_days_would_have_needed() -> None:
    """With its first factor, a strategy that uses the model would have spent the right share of the past."""
    past = campaign("1458", "June", 10, 1).past
    evidence = PriceEvidence(0.3, 0.25)
    for share in BUDGETS.values():
        ways = strategies(past, share, (2.0, 4.0), evidence)
        for name in (LINEAR, PACED, CORRECTED):
            bids = ways[name].bids(ways[name].start, past.chance)
            assert past.price[bids > past.price].sum() == pytest.approx(share * past.price.sum(), rel=0.02)
        pace = Pace(len(past.price) / 2, 2.0, 4.0)
        assert [each.pace for each in ways.values()] == [None, None, pace, pace]
        assert [each.evidence for each in ways.values()] == [None, None, None, evidence]
        half = strategies(past, share, (2.0, 4.0), evidence, volume=0.5)
        assert [each.start for each in half.values()] == [each.start for each in ways.values()]
        assert half[PACED].pace == replace(pace, requests=pace.requests / 2)


def test_a_gain_of_the_promised_size_is_seen_in_four_of_five_tests() -> None:
    """Many tests are made up, with as many clicks as published, in which one strategy buys that much more."""
    measured = [campaign("1458", "June", 10, 3), campaign("2997", "October", 20, 3)]
    results = [each for one in measured for each in bidding.bid(one, (2.0, 4.0), PriceEvidence(0.0, 1.0))]
    promised = bidding._smallest_gains(results, "1/8")[f"{LINEAR} over {FIXED}"]
    main = [each for each in results if each.budget == "1/8"]
    random, seen, differ, simple = np.random.default_rng(1), 0, 0.0, 0.0
    for one in measured:
        counted = bidding.clicks_by_people([each for each in main if each.campaign is one])
        scale = CAMPAIGNS[one.name]["published"]["test"]["clicks"] / one.clicks
        differ += scale * ((counted[:, 1] - counted[:, 0]) ** 2).sum()
        simple += scale * counted[:, 0].sum()
    more = promised * simple
    for _ in range(60):
        only_linear, only_fixed = (random.poisson((differ + sign * more) / 2000, 1000) for sign in (1, -1))
        both = random.poisson((simple - (differ - more) / 2) / 1000, 1000)
        sums = np.column_stack([both + only_fixed, both + only_linear]).astype(np.float64)
        seen += with_interval(sums, partial(gained, simpler=0, other=1))["low"] > 0
    assert 0.65 < seen / 60 < 0.95


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return store_training_days(tmp_path)


def test_a_campaign_learns_from_the_days_before(folder: Path) -> None:
    def local(time_us: int) -> date:
        return date.fromordinal(date(1970, 1, 1).toordinal() + (time_us + AHEAD_US) // DAY_US)

    with open_training(folder) as con:
        clicks.prepare(con, [SETTINGS_DAYS, *MEASURED_DAYS])
        for period in (SETTINGS_DAYS, *MEASURED_DAYS):
            for each in bidding.campaigns(con, period):
                start = date.fromisoformat(CAMPAIGNS[each.name]["training"][0])
                assert each.past.days == (period.first - start).days
                assert each.past.requests == pytest.approx(120, rel=0.5)
                assert local(int(each.past.day.max()) * DAY_US - AHEAD_US) < period.first
                assert local(each.days[0].start_us) == period.first
                assert local(each.days[-1].start_us) == period.last
                for offered in each.days:
                    assert len(offered.price) == 120
                    assert (np.diff(offered.time_us) >= 0).all()
                    assert (offered.time_us >= offered.start_us).all()
                    assert (offered.time_us < offered.start_us + DAY_US).all()


def test_the_comparison_runs_on_logs(folder: Path) -> None:
    """One of two sites is much better, and the model learns it."""
    found = bidding.run(folder)["comparison"]
    assert set(found["1/2"]["clicks_by_campaign"]) == set(CAMPAIGNS)
    linear, fixed = (found["1/2"]["all"][name]["clicks"] for name in (LINEAR, FIXED))
    assert linear > 1.2 * fixed
