"""Chooses a click model on days before the test days.

No model is judged on days that led to its settings:

1. Settings. Each kind of model learns on 6 and 7 June with a few settings and is measured on 8 and 9 June.
   The best setting goes on, for October as well.
2. Comparison. The June campaigns are measured on 10 to 12 June, each October campaign on its last training
   day. A model learns from everything that was known before the first measured day, for all campaigns.
3. Choice. The simplest model stays unless a more complex one is better beyond chance. All models are compared
   with the same moving level. How fast it follows the clicks is chosen on these days as well, with logistic
   regression: in step 1 the level hardly moved, so those days cannot tell.
"""

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any, Final, Protocol

import duckdb
import numpy as np
import pyarrow as pa
from numpy.typing import NDArray

from ad_bidding import clicks
from ad_bidding.clicks import Period
from ad_bidding.dataset import CAMPAIGNS, open_training
from live_ranking.learning import logistic, network, trees
from live_ranking.learning.calibration import Rule, correct
from live_ranking.learning.facts import Floats
from live_ranking.learning.measures import interval, losses, places, slope

_JUNE: Final = tuple(name for name, facts in CAMPAIGNS.items() if facts["season"] == 2)
SETTINGS_DAYS: Final = Period("8 and 9 June", _JUNE, date(2013, 6, 8), date(2013, 6, 9))
MEASURED_DAYS: Final = (
    Period("June", _JUNE, date(2013, 6, 10), date(2013, 6, 12)),
    *(
        Period("October", (name,), *[date.fromisoformat(facts["training"][1])] * 2)
        for name, facts in CAMPAIGNS.items()
        if facts["season"] == 3
    ),
)

_PLACE: Final = (
    "campaign", "exchange", "size", "visibility", "format", "site", "slot", "system", "browser",
)  # fmt: skip
_PAIRS: Final = ("system*format", "browser*exchange")
_MORE: Final = ("floor", "size*visibility")
_FEW_VALUES: Final = ("campaign", "exchange", "size", "visibility", "format", "system", "browser")
_MINUTE_US: Final = 60_000_000
_HOUR_US: Final = 60 * _MINUTE_US


class Model(Protocol):
    def predict(self, table: pa.Table) -> Floats: ...


@dataclass(frozen=True, slots=True)
class Kind:
    """One kind of model with the settings that it may choose from."""

    name: str
    learn: Callable[[pa.Table, Floats, Floats, Any], Model]
    settings: tuple[Any, ...]


# From the simplest to the most complex. The first one knows the campaign only, so it predicts its average.
KINDS: Final = (
    Kind("campaign average", logistic.fit, (logistic.Settings(("campaign",), 0, free=("campaign",)),)),
    Kind(
        "logistic regression",
        logistic.fit,
        tuple(
            logistic.Settings(facts, shrinkage, free=("campaign",))
            for facts in (_PLACE, _PLACE + _PAIRS, _PLACE + _PAIRS + _MORE)
            for shrinkage in (1, 2, 4)
        ),
    ),
    Kind(
        "boosted trees",
        trees.fit,
        tuple(
            trees.Settings(_FEW_VALUES, tuple(clicks.NUMBERS), leaves, rounds)
            for leaves in (7, 15, 31)
            for rounds in (100, 200)
        ),
    ),
    Kind(
        "neural network",
        network.fit,
        tuple(
            network.Settings(_PLACE, 8, True, layers, 2, 5, passes, speed, dropout)
            for layers, speed, dropout in (((), 0.005, 0), ((32,), 0.002, 0.3))
            for passes in (3, 5)
        ),
    ),
)
RULES: Final = tuple(
    Rule(prior, hours * _HOUR_US, clicks.OUTCOME_AFTER_US, 10 * _MINUTE_US)
    for prior, hours in product((10, 20, 50, 100), (12, 24, 48))
)


def run(folder: Path) -> dict[str, Any]:
    with open_training(folder) as con:
        clicks.prepare(con, [SETTINGS_DAYS, *MEASURED_DAYS])
        chosen, tried = _choose_settings(con)
        ads = Ads(pa.concat_tables([_measure(con, period, chosen) for period in MEASURED_DAYS]))
    names = [kind.name for kind in KINDS]
    rule, rules = _choose_rule(ads, names[1])
    model, steps = choose(names, ads.by_people(*(ads.loss(name, rule) for name in names)))
    return {
        "settings": tried,
        "comparison": report_models(ads, names, rule),
        "steps": steps,
        "choice": model,
        "level_rules": rules,
        "level": report_level(ads, model, rule),
    }


def _choose_settings(con: duckdb.DuckDBPyConnection) -> tuple[dict[str, Any], dict[str, Any]]:
    rows = clicks.learning_rows(con, SETTINGS_DAYS.first)
    chosen, tried = {}, {}
    for kind in KINDS:
        models = learn(rows, {str(number): (kind, each) for number, each in enumerate(kind.settings)})
        ads = Ads(predict(con, SETTINGS_DAYS, models))
        loss = [float(ads.loss(name).sum() / ads.happened.sum()) for name in models]
        best = int(np.argmin(loss))
        chosen[kind.name] = kind.settings[best]
        tried[kind.name] = [
            asdict(each) | {"loss_per_click": loss[number], "chosen": number == best}
            for number, each in enumerate(kind.settings)
        ]
    return chosen, tried


def _measure(con: duckdb.DuckDBPyConnection, period: Period, settings: Mapping[str, Any]) -> pa.Table:
    """Let every kind of model learn what was known before a period, and predict its ads."""
    rows = clicks.learning_rows(con, period.first)
    return predict(con, period, learn(rows, {kind.name: (kind, settings[kind.name]) for kind in KINDS}))


def learn(rows: tuple[pa.Table, Floats, Floats], wanted: Mapping[str, tuple[Kind, Any]]) -> dict[str, Model]:
    """Let several models learn from the same rows."""
    with ThreadPoolExecutor(3) as pool:
        models = pool.map(lambda each: each[0].learn(*rows, each[1]), wanted.values())
        return dict(zip(wanted, models, strict=True))


def predict(
    con: duckdb.DuckDBPyConnection, period: Period, models: Mapping[str, Model], offered: str = "ads"
) -> pa.Table:
    """Return the ads of a period with its name and a column of log-odds from every model."""
    parts = []
    needed = ["happened", "in_time", "time_us", "day", "hour", "price", "people", "campaign", "exchange"]
    with ThreadPoolExecutor(3) as pool:
        for rows in clicks.measured_rows(con, period, offered):
            table = pa.table(rows)
            predicted = {name: pool.submit(model.predict, table) for name, model in models.items()}
            part = table.select(needed)
            for name, log_odds in predicted.items():
                part = part.append_column(name, pa.array(log_odds.result()))
            parts.append(part)
    ads = pa.concat_tables(parts)
    return ads.append_column("period", pa.array([period.name] * ads.num_rows))


class Ads:
    """Predicted ads as arrays."""

    def __init__(self, table: pa.Table) -> None:
        self._table = table
        self.happened: Floats = self.column("happened")
        self.campaign: NDArray[np.int64] = self.column("campaign").astype(np.int64)

    def column(self, name: str) -> NDArray[Any]:
        found: NDArray[Any] = self._table[name].to_numpy()
        return found

    def coded(self, name: str) -> tuple[list[str], NDArray[np.int64]]:
        """Return the different values of a column, and which of them each ad has."""
        coded = self._table[name].combine_chunks().dictionary_encode("encode")
        values = [str(value) for value in coded.dictionary.to_pylist()]
        return values, coded.indices.to_numpy().astype(np.int64)

    def log_odds(self, model: str, rule: Rule | None = None) -> Floats:
        """Return the predictions of a model, with the level that the rule would have given them live."""
        if rule is None:
            return self.column(model)
        return correct(
            self.column(model), self.column("in_time"), self.column("time_us"), self.campaign, rule
        )

    def loss(self, model: str, rule: Rule | None = None) -> Floats:
        return losses(self.log_odds(model, rule), self.happened)

    def by_people(self, *values: Floats, rows: NDArray[np.bool_] | slice = slice(None)) -> Floats:
        """Add values up for each group of viewers, with one column for each kind of value."""
        people = self.column("people")[rows]
        return np.column_stack([np.bincount(people, each[rows], 1000) for each in values])


def choose(
    names: Sequence[str], sums: Floats, gain: Callable[..., Floats] | None = None, what: str = "model"
) -> tuple[str, list[dict[str, Any]]]:
    """Go from the simplest model to the most complex, and move on only if the next is better beyond chance.

    ``sums`` has one row per group of viewers and one column per model, usually with its loss. ``gain`` says
    how much better one column is than a simpler one.
    """
    current, steps = 0, []
    for other in range(1, len(names)):
        better = with_interval(sums, partial(gain or _saved, simpler=current, other=other))
        replaces = better["low"] > 0
        steps.append({what: names[other], "than": names[current], "better_by": better, "replaces": replaces})
        current = other if replaces else current
    return names[current], steps


def _choose_rule(ads: Ads, model: str) -> tuple[Rule, list[dict[str, Any]]]:
    loss = [float(ads.loss(model, rule).sum() / ads.happened.sum()) for rule in RULES]
    best = int(np.argmin(loss))
    return RULES[best], [
        asdict(rule) | {"loss_per_click": loss[number], "chosen": number == best}
        for number, rule in enumerate(RULES)
    ]


def report_models(ads: Ads, names: Sequence[str], rule: Rule) -> dict[str, Any]:
    """Compare all models with the same moving level, for all measured days and for each season."""
    periods, period = ads.coded("period")
    days = {"all": np.ones(len(period), bool)} | {
        name: period == number for number, name in enumerate(periods)
    }
    log_odds = {name: ads.log_odds(name, rule) for name in names}
    loss = [losses(log_odds[name], ads.happened) for name in names]
    ranks = {name: _ranks(ads, log_odds[name]) for name in names}
    bought = {name: _bought(ads, log_odds[name]) for name in names}
    found: dict[str, Any] = {}
    for when, rows in days.items():
        lost = ads.by_people(*loss, rows=rows)
        found[when] = {"ads": int(rows.sum()), "clicks": int(ads.happened[rows].sum()), "models": {}}
        for number, name in enumerate(names):
            counted = ads.by_people(ranks[name], bought[name], ads.happened, rows=rows)
            found[when]["models"][name] = {
                "loss_saved": with_interval(lost, partial(_saved, simpler=0, other=number)),
                "click_scores_higher": with_interval(counted, partial(_ratio, part=0, whole=2)),
                "clicks_for_an_eighth_of_the_money": with_interval(counted, partial(_ratio, part=1, whole=2)),
            }
    return found


def report_level(ads: Ads, model: str, rule: Rule) -> dict[str, Any]:
    """Compare predicted with actual clicks, for the level that was learned and for the one that moves."""
    log_odds = {"learned": ads.log_odds(model), "moving": ads.log_odds(model, rule)}
    chance = {name: 1 / (1 + np.exp(-each)) for name, each in log_odds.items()}
    prices = ("up to 30", "31 to 80", "81 to 150", "over 150")
    hours = ("0 to 5", "6 to 11", "12 to 17", "18 to 23")
    groups = {
        **{name: ads.coded(name) for name in ("period", "campaign", "day", "exchange")},
        "hours": (hours, ads.column("hour") // 6),
        "price": (prices, np.digitize(ads.column("price"), (30, 80, 150), right=True)),
    }
    found: dict[str, Any] = {
        "rule": asdict(rule),
        "slope": {},
        "loss_per_click": {},
        "predicted_per_click": {},
    }
    for number, name in enumerate(groups["period"][0]):
        rows = groups["period"][1] == number
        stretch, error = slope(log_odds["moving"][rows], ads.happened[rows])
        found["slope"][name] = {"value": stretch, "error": error}
        found["loss_per_click"][name] = {
            each: float(losses(values[rows], ads.happened[rows]).sum() / ads.happened[rows].sum())
            for each, values in log_odds.items()
        }
    for name, (values, number) in groups.items():
        clicked = np.bincount(number, ads.happened, len(values))
        found["predicted_per_click"][name] = {
            value: {"clicks": int(clicked[place])}
            | {each: float(np.bincount(number, chance[each])[place] / clicked[place]) for each in chance}
            for place, value in enumerate(values)
            if clicked[place]
        }
    return found


def _ranks(ads: Ads, log_odds: Floats) -> Floats:
    """Return for each click the share of the campaign's other ads that score lower, and 0 for other ads."""
    found = np.zeros(len(log_odds))
    for campaign in np.unique(ads.campaign):
        rows = ads.campaign == campaign
        found[rows & (ads.happened == 1)] = places(log_odds[rows], ads.happened[rows])
    return found


def _bought(ads: Ads, log_odds: Floats) -> Floats:
    """Return the clicks that an eighth of the money buys, if the most predicted clicks per price go first."""
    found, price = np.zeros(len(log_odds)), np.maximum(ads.column("price"), 1)
    for campaign in np.unique(ads.campaign):
        rows = np.flatnonzero(ads.campaign == campaign)
        best = rows[np.argsort(np.log(price[rows]) - log_odds[rows], kind="stable")]
        chosen = best[np.cumsum(price[best]) <= price[rows].sum() / 8]
        found[chosen] = ads.happened[chosen]
    return found


def _saved(sums: Floats, simpler: int, other: int) -> Floats:
    """How much smaller the loss of a model is than that of a simpler one, as a share of the first model's."""
    saved: Floats = (sums[:, simpler] - sums[:, other]) / sums[:, 0]
    return saved


def _ratio(sums: Floats, part: int, whole: int) -> Floats:
    ratio: Floats = sums[:, part] / sums[:, whole]
    return ratio


def with_interval(sums: Floats, statistic: Callable[[Floats], Floats]) -> dict[str, float]:
    low, high = interval(sums, statistic)
    return {"value": float(statistic(sums.sum(axis=0, keepdims=True))[0]), "low": low, "high": high}
