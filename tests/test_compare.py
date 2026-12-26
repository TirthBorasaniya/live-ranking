"""The comparison of click models: what each may see, and when a more complex one replaces a simpler one."""

import random
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from ad_bidding import compare, dataset
from ad_bidding.compare import KINDS, MEASURED_DAYS, RULES, SETTINGS_DAYS, Ads, choose
from live_ranking.learning import logistic, trees
from live_ranking.learning.facts import Floats
from tests.ad_logs import ad, write_log


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """Every campaign on its training days. One of two sites is much better. Every day has its own slot."""
    random.seed(3)
    logs: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
    for campaign, facts in dataset.CAMPAIGNS.items():
        part = f"training{'2nd' if facts['season'] == 2 else '3rd'}"
        first, last = (date.fromisoformat(day) for day in facts["training"])
        for day in range(first.toordinal(), last.toordinal() + 1):
            text = date.fromordinal(day).strftime("%Y%m%d")
            shown, clicked = logs.setdefault(f"{part}/{{}}.{text}.txt.bz2", ([], []))
            for n in range(120):
                good = random.random() < 0.5
                row = ad(
                    f"{campaign}-{text}-{n}",
                    f"{text}{8 + n // 10:02}{6 * (n % 10):02}00000",
                    f"viewer-{random.randrange(5000)}",
                    campaign=campaign,
                    site="good" if good else "bad",
                    slot=f"slot-{text}",
                    price=random.randrange(10, 200),
                )
                shown.append(row)
                clicked += [row] if random.random() < (0.4 if good else 0.05) else []
    for name, rows in logs.items():
        for kind, chosen in zip(("imp", "clk"), rows, strict=True):
            write_log(tmp_path / name.format(kind), chosen)
    dataset.store(tmp_path, tmp_path / "ads", [name.format(kind) for name in logs for kind in ("imp", "clk")])
    return tmp_path / "ads"


def test_no_model_sees_the_days_that_it_is_measured_on(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[set[str]] = []
    used: list[Any] = []

    def watched(learn: Callable[..., Any]) -> Callable[..., Any]:
        def spy(table: pa.Table, happened: Floats, weight: Floats, settings: Any) -> Any:
            seen.append(set(table["slot"].to_pylist()))
            used.append(settings)
            return learn(table, happened, weight, settings)

        return spy

    good, bad = (logistic.Settings(("campaign", fact), 1, ("campaign",)) for fact in ("site", "exchange"))
    few = [KINDS[0], replace(KINDS[1], settings=(good, bad))]
    monkeypatch.setattr(compare, "KINDS", [replace(kind, learn=watched(kind.learn)) for kind in few])
    found = compare.run(folder)

    def slots(until: date) -> set[str]:
        days = {
            date.fromordinal(day)
            for facts in dataset.CAMPAIGNS.values()
            for day in range(
                *(date.fromisoformat(end).toordinal() + n for n, end in enumerate(facts["training"]))
            )
        }
        return {f"slot-{day:%Y%m%d}" for day in days if day < until}

    starts = [SETTINGS_DAYS.first] * 3 + [period.first for period in MEASURED_DAYS for _ in few]
    assert seen == [slots(start) for start in starts]
    assert found["choice"] == "logistic regression"
    assert [each["chosen"] for each in found["settings"]["logistic regression"]] == [True, False]
    assert used[3:].count(good) == len(MEASURED_DAYS), "the better setting goes on"
    assert bad not in used[3:]
    counted = found["comparison"]
    assert (counted["June"]["ads"], counted["October"]["ads"]) == (5 * 3 * 120, 4 * 120)
    assert counted["all"]["clicks"] == counted["June"]["clicks"] + counted["October"]["clicks"]
    level = found["level"]["predicted_per_click"]
    assert sum(each["clicks"] for each in level["campaign"].values()) == counted["all"]["clicks"]
    assert 0.8 < level["period"]["June"]["moving"] < 1.25


def test_trees_learn_from_the_counters(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = trees.Settings(("campaign",), ("site_rate",), leaves=4, rounds=60)
    monkeypatch.setattr(compare, "KINDS", [KINDS[0], replace(KINDS[2], settings=(settings,))])
    assert compare.run(folder)["choice"] == "boosted trees"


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


def test_an_eighth_of_the_money_goes_to_the_best_ads_first() -> None:
    random_ = np.random.default_rng(4)
    count, price = 400, random_.integers(0, 300, 400)
    log_odds, happened = random_.normal(-3, 1, count), (random_.random(count) < 0.2).astype(np.float64)
    campaign = np.where(np.arange(count) % 2, "1458", "2821")
    ads = Ads(pa.table({"happened": happened, "campaign": campaign, "price": price}))
    plain = 0.0
    for name in ("1458", "2821"):
        rows = [row for row in range(count) if campaign[row] == name]
        money, paid = sum(int(price[row]) for row in rows) / 8, 0
        for row in sorted(rows, key=lambda row: -np.exp(log_odds[row]) / max(price[row], 1)):
            paid += max(price[row], 1)
            if paid > money:
                break
            plain += happened[row]
    assert compare._bought(ads, log_odds).sum() == plain > 0


def test_clicks_are_ranked_within_their_campaign() -> None:
    ads = Ads(pa.table({"happened": [1.0, 0, 0, 1, 0], "campaign": ["1", "1", "1", "2", "2"]}))
    found = compare._ranks(ads, np.array([2.0, 1, 3, -5, -5]))
    assert found.tolist() == [0.5, 0, 0, 0.5, 0]


def test_a_click_that_comes_too_late_does_not_move_the_level() -> None:
    count = 300
    rows = {"campaign": ["1458"] * count, "time_us": np.arange(count) * 60_000_000, "model": np.zeros(count)}
    clicked = Ads(pa.table(rows | {"happened": np.ones(count), "in_time": np.ones(count)}))
    late = Ads(pa.table(rows | {"happened": np.ones(count), "in_time": np.zeros(count)}))
    assert late.log_odds("model", RULES[0])[-1] < 0 < clicked.log_odds("model", RULES[0])[-1]
