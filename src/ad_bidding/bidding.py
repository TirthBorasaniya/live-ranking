"""Compares ways to bid on days before the test days.

The click model is fixed. Bids go through the same steps on the same days as the click models did in
``compare``:

1. Settings. How strongly the pace corrects, and what the price of an ad says about its click, come from 8 and
   9 June, for October as well.
2. Comparison. Every strategy bids for the ads of 10 to 12 June and of the last training day of each October
   campaign. Its budget and its first bids come from the days before.
3. Choice. The simplest strategy stays unless a more complex one buys more clicks beyond chance.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa
from numpy.typing import NDArray

from ad_bidding import clicks, protocol
from ad_bidding.bids import Pace, PriceEvidence, Strategy, best_fixed_bid, spending_factor
from ad_bidding.clicks import Period
from ad_bidding.compare import MEASURED_DAYS, SETTINGS_DAYS, choose, with_interval
from ad_bidding.dataset import AHEAD_US, CAMPAIGNS, open_training
from ad_bidding.replay import DAY_US, Bought, Day, replay
from live_ranking.learning import logistic
from live_ranking.learning.facts import Floats
from live_ranking.learning.measures import losses, unexplained

# Shares of what a campaign usually spent per day. The second one decides which strategy is used.
BUDGETS: Final = {"1/2": 1 / 2, "1/8": 1 / 8, "1/32": 1 / 32}
MAIN_BUDGET: Final = "1/8"
FIXED_BIDS: Final = tuple(range(5, 301, 5))
# Strength and limit of the pace.
PACES: Final = tuple(product((0.5, 1.0, 2.0), (2.0, 4.0)))
# From the simplest to the most complex. Each one adds something to the one before.
STRATEGIES: Final = ("fixed bid", "linear bid", "paced bid", "paced bid, corrected for the price")
# The third strategy without a moving level, to show what the level does.
STILL: Final = "paced bid, level stands still"
# What the best factor of the day would have bought. It is only known afterwards.
LIMIT: Final = "best factor in hindsight"
# A gain of so many standard errors is seen beyond chance in four of five cases.
_SEEN: Final = 1.96 + 0.84
_PEOPLE: Final = 1000


@dataclass(frozen=True, slots=True)
class Past:
    """The ads of a campaign that its strategies learn from, in the order of time, with their weights."""

    day: NDArray[np.int64]
    price: Floats
    chance: Floats
    happened: Floats
    weight: Floats

    @property
    def days(self) -> int:
        return len(np.unique(self.day))

    @property
    def requests(self) -> float:
        """The usual number of requests per day."""
        return float(self.weight.sum()) / self.days

    @property
    def cost(self) -> float:
        """What all ads of a usual day cost."""
        return float(self.weight @ self.price) / self.days


@dataclass(frozen=True, slots=True)
class Campaign:
    """What one campaign was offered in a period, day by day, and before it."""

    name: str
    period: str
    past: Past
    days: tuple[Day, ...]
    people: tuple[NDArray[np.int64], ...]

    @property
    def clicks(self) -> float:
        """How many of the offered ads were clicked."""
        return sum(float(day.happened.sum()) for day in self.days)


@dataclass(frozen=True, slots=True)
class Result:
    """What a strategy bought for one campaign. ``clicks`` is counted for each group of viewers.

    ``gap`` is the average distance between the share of the budget that was spent and the share of the day's
    requests that had come, added over the days.
    """

    campaign: Campaign
    budget: str
    strategy: str
    money: float
    clicks: Floats
    spent: float
    expected: float
    gap: float


def run(folder: Path) -> dict[str, Any]:
    with open_training(folder) as con:
        clicks.prepare(con, [SETTINGS_DAYS, *MEASURED_DAYS])
        first = campaigns(con, SETTINGS_DAYS)
        measured = [each for period in MEASURED_DAYS for each in campaigns(con, period)]
    return report(first, measured)


def report(first: Sequence[Campaign], measured: Sequence[Campaign]) -> dict[str, Any]:
    """Choose the settings on the first days, and compare the strategies on the measured ones."""
    evidence, says = _learn_evidence(first)
    pace, tried = _choose_pace(first, evidence)
    results = [each for campaign in measured for each in _bid(campaign, pace, evidence)]
    main = _clicks([each for each in results if each.budget == MAIN_BUDGET])
    choice, steps = choose(STRATEGIES, main, _gained, "strategy")
    return {
        "price": says,
        "pace": tried,
        "comparison": {budget: _compare(results, budget) for budget in BUDGETS},
        "steps": steps,
        "choice": choice,
        "smallest_gain_seen_by_the_test": {budget: _smallest_gains(results, budget) for budget in BUDGETS},
    }


def learn(con: duckdb.DuckDBPyConnection, until: date) -> tuple[logistic.Logistic, dict[str, Past]]:
    """Let the click model learn from the days before ``until``, and return them by campaign."""
    table, happened, weight = clicks.learning_rows(con, until)
    model = logistic.fit(table, happened, weight, protocol.MODELS[protocol.CLICK_MODEL])
    day, chance = _local_day(table["time_us"].to_numpy()), _chance(model.predict(table))
    price, campaign = table["price"].to_numpy().astype(np.float64), table["campaign"].to_numpy()
    return model, {
        str(name): Past(day[rows], price[rows], chance[rows], happened[rows], weight[rows])
        for name in np.unique(campaign.astype(str))
        for rows in [campaign == name]
    }


def campaigns(con: duckdb.DuckDBPyConnection, period: Period) -> list[Campaign]:
    """Return what each campaign was offered in a period, with predictions learned on the days before."""
    model, past = learn(con, period.first)
    needed = ["campaign", "time_us", "price", "happened", "in_time", "people"]
    parts = [pa.table(rows) for rows in clicks.measured_rows(con, period)]
    offered = pa.concat_tables(
        part.select(needed).append_column("log_odds", pa.array(model.predict(part))) for part in parts
    ).sort_by([("time_us", "ascending")])
    return [
        Campaign(
            name, period.name, past[name], *_by_day(offered.filter(offered["campaign"].to_numpy() == name))
        )
        for name in period.campaigns
    ]


def _by_day(ads: pa.Table) -> tuple[tuple[Day, ...], tuple[NDArray[np.int64], ...]]:
    columns = {name: ads[name].to_numpy() for name in ads.column_names if name != "campaign"}
    numbers, first = np.unique(_local_day(columns["time_us"]), return_index=True)
    days, people = [], []
    for number, start, end in zip(numbers, first, [*first[1:], len(ads)], strict=True):
        part = {name: values[start:end] for name, values in columns.items()}
        days.append(
            Day(
                int(number) * DAY_US - AHEAD_US,
                part["time_us"],
                part["price"].astype(np.float64),
                part["log_odds"],
                part["happened"],
                part["in_time"],
            )
        )
        people.append(part["people"])
    return tuple(days), tuple(people)


def _local_day(time_us: NDArray[np.int64]) -> NDArray[np.int64]:
    day: NDArray[np.int64] = (time_us + AHEAD_US) // DAY_US
    return day


def _learn_evidence(first: Sequence[Campaign]) -> tuple[PriceEvidence, dict[str, Any]]:
    """Compare clicks with the predictions of a model that did not see them, by the price of the ad."""
    days = [day for campaign in first for day in campaign.days]
    price = np.log(np.maximum(np.concatenate([day.price for day in days]), 1))
    log_odds = np.concatenate([day.log_odds for day in days])
    happened = np.concatenate([day.happened for day in days])
    (constant, power), (_, error) = unexplained(price, log_odds, happened)
    known = losses(log_odds, happened).sum()
    more = losses(log_odds + constant + power * price, happened).sum()
    return PriceEvidence(float(power), float(np.exp(constant))), {
        "power": float(power),
        "error": float(error),
        "right_at": float(np.exp(-constant / power)),
        "loss_saved": float(1 - more / known),
    }


def _choose_pace(
    first: Sequence[Campaign], evidence: PriceEvidence
) -> tuple[tuple[float, float], list[dict[str, Any]]]:
    """Choose the pace that buys the most predicted clicks. The real ones are too few to tell.

    Predictions are corrected for the price, or a pace that buys cheap ads would look better than it is.
    """
    gains: dict[tuple[float, float], dict[str, float]] = {pace: {} for pace in PACES}
    for budget, share in BUDGETS.items():
        bought = dict.fromkeys([None, *PACES], 0.0)
        for campaign in first:
            past = campaign.past
            start = spending_factor(past.chance, past.price, past.weight, share)
            for pace in bought:
                strategy = Strategy(start, Pace(past.requests, *pace) if pace else None)
                results = replay(campaign.days, share * past.cost, strategy, protocol.LEVEL)
                for day, each in zip(campaign.days, results, strict=True):
                    predicted = _chance(day.log_odds) * evidence.factor(day.price)
                    bought[pace] += float(predicted[each.ads].sum())
        for pace in PACES:
            gains[pace][budget] = bought[pace] / bought[None] - 1
    best = max(PACES, key=lambda pace: sum(gains[pace].values()))
    return best, [
        {"strength": pace[0], "limit": pace[1], "more_than_without": gains[pace], "chosen": pace == best}
        for pace in PACES
    ]


def strategies(
    past: Past, share: float, pace: tuple[float, float], evidence: PriceEvidence
) -> dict[str, Strategy]:
    """Return the strategies for a budget that is this share of what the campaign usually spent per day."""
    days = [past.day == day for day in np.unique(past.day)]
    by_day = [(past.price[rows], past.happened[rows], past.weight[rows]) for rows in days]
    start = spending_factor(past.chance, past.price, past.weight, share)
    own_pace = Pace(past.requests, *pace)
    corrected = past.chance * evidence.factor(past.price)
    ways = (
        Strategy(best_fixed_bid(by_day, share * past.cost, FIXED_BIDS), fixed=True),
        Strategy(start),
        Strategy(start, own_pace),
        Strategy(spending_factor(corrected, past.price, past.weight, share), own_pace, evidence),
    )
    return dict(zip(STRATEGIES, ways, strict=True))


def _bid(campaign: Campaign, pace: tuple[float, float], evidence: PriceEvidence) -> list[Result]:
    """Let every strategy bid for a campaign with every budget."""
    found = []
    # So many predicted clicks speak for no change that nothing moves this level.
    still = replace(protocol.LEVEL, prior=1e12)
    for budget, share in BUDGETS.items():
        money, ways = share * campaign.past.cost, strategies(campaign.past, share, pace, evidence)
        bought = {name: replay(campaign.days, money, way, protocol.LEVEL) for name, way in ways.items()}
        bought[STILL] = replay(campaign.days, money, ways["paced bid"], still)
        bought[LIMIT] = [_hindsight(day, money) for day in campaign.days]
        found += [_count(campaign, budget, name, each) for name, each in bought.items()]
    return found


def _hindsight(day: Day, money: float) -> Bought:
    chance = _chance(day.log_odds)
    share = min(money / float(day.price.sum()), 1.0)
    ads = spending_factor(chance, day.price, np.ones(len(chance)), share) * chance > day.price
    return Bought(ads, chance * ads)


def _count(campaign: Campaign, budget: str, strategy: str, bought: Sequence[Bought]) -> Result:
    days = list(zip(campaign.days, campaign.people, bought, strict=True))
    money = BUDGETS[budget] * campaign.past.cost
    clicked = [np.bincount(people[each.ads], day.happened[each.ads], _PEOPLE) for day, people, each in days]
    spent = [np.cumsum(day.price * each.ads) for day, _, each in days]
    gaps = [np.abs(each / money - np.arange(1, len(each) + 1) / len(each)).mean() for each in spent]
    return Result(
        campaign,
        budget,
        strategy,
        money * len(days),
        np.sum(clicked, axis=0),
        float(sum(each[-1] for each in spent)),
        sum(float(each.expected.sum()) for each in bought),
        float(sum(gaps)),
    )


def _compare(results: Sequence[Result], budget: str) -> dict[str, Any]:
    """Report every strategy with one budget, for all measured days, for each season and by campaign."""
    own = [each for each in results if each.budget == budget]
    seasons = dict.fromkeys(each.campaign.period for each in own)
    periods = {"all": own} | {
        name: [each for each in own if each.campaign.period == name] for name in seasons
    }
    found: dict[str, Any] = {name: _sum_up(rows) for name, rows in periods.items()}
    found["clicks_by_campaign"] = {
        each.campaign.name: {
            other.strategy: int(other.clicks.sum()) for other in own if other.campaign is each.campaign
        }
        for each in own
    }
    return found


def _sum_up(results: Sequence[Result]) -> dict[str, dict[str, Any]]:
    counted, found = _clicks(results), {}
    for name in (*STRATEGIES, STILL, LIMIT):
        rows = [each for each in results if each.strategy == name]
        bought, spent = sum(float(each.clicks.sum()) for each in rows), sum(each.spent for each in rows)
        # The logs give prices for a thousand ads, in hundredths of a yuan.
        entry: dict[str, Any] = {"clicks": int(bought), "cost_per_click": spent / 1000 / max(bought, 1)}
        if name != LIMIT:
            entry["spent"] = spent / sum(each.money for each in rows)
            entry["gap"] = sum(each.gap for each in rows) / sum(len(each.campaign.days) for each in rows)
        if name not in (STRATEGIES[0], LIMIT):
            entry["expected_per_click"] = sum(each.expected for each in rows) / max(bought, 1)
        if name in STRATEGIES[1:]:
            number = STRATEGIES.index(name)
            entry["more_than"] = {
                STRATEGIES[simpler]: with_interval(counted, partial(_gained, simpler=simpler, other=number))
                for simpler in range(number)
            }
        found[name] = entry
    return found


def _clicks(results: Sequence[Result]) -> Floats:
    """Return the clicks of each group of viewers, with one column for each strategy."""
    counted: Floats = np.zeros((_PEOPLE, len(STRATEGIES)))
    for each in results:
        if each.strategy in STRATEGIES:
            counted[:, STRATEGIES.index(each.strategy)] += each.clicks
    return counted


def _smallest_gains(results: Sequence[Result], budget: str) -> dict[str, float]:
    """Return which gains the test will see, if its days are like the measured ones.

    Chance moves only the clicks that one of two strategies buys and the other does not. How many the test has
    follows from the published number of its clicks.
    """
    spread, bought = np.zeros((len(STRATEGIES),) * 2), np.zeros(len(STRATEGIES))
    for period in dict.fromkeys(each.campaign.period for each in results):
        rows = [each for each in results if (each.budget, each.campaign.period) == (budget, period)]
        measured = {each.campaign.name: each.campaign.clicks for each in rows}
        coming = sum(CAMPAIGNS[name]["published"]["test"]["clicks"] for name in measured)
        more, counted = coming / sum(measured.values()), _clicks(rows)
        spread += more * ((counted[:, :, None] - counted[:, None, :]) ** 2).sum(axis=0)
        bought += more * counted.sum(axis=0)
    return {
        f"{STRATEGIES[other]} over {STRATEGIES[simpler]}": float(
            _SEEN * np.sqrt(spread[simpler, other]) / bought[simpler]
        )
        for other in range(1, len(STRATEGIES))
        for simpler in range(other)
    }


def _gained(sums: Floats, simpler: int, other: int) -> Floats:
    """How many more clicks a strategy buys than a simpler one, as a share. No click counts like one."""
    simple = np.maximum(sums[:, simpler], 1)
    gained: Floats = (sums[:, other] - simple) / simple
    return gained


def _chance(log_odds: Floats) -> Floats:
    chance: Floats = 1 / (1 + np.exp(-log_odds))
    return chance
