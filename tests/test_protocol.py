"""The protocol in the code and the one in the documentation must say the same."""

import json
from dataclasses import asdict
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from ad_bidding import bidding, bids, protocol
from ad_bidding.compare import KINDS, MEASURED_DAYS, RULES, SETTINGS_DAYS
from ad_bidding.dataset import CAMPAIGNS

ROOT = Path(__file__).parents[1]
TEXT = (ROOT / "docs" / "ads-protocol.md").read_text()
LINES = " ".join(TEXT.split())


def test_every_fixed_setting_was_among_the_compared_ones() -> None:
    assert list(protocol.MODELS) == [kind.name for kind in KINDS]
    for kind in KINDS:
        assert protocol.MODELS[kind.name] in kind.settings
    assert protocol.LEVEL in RULES


def test_the_text_names_the_fixed_settings() -> None:
    assert f"{protocol.CLICK_MODEL.capitalize()} is used for bids" in TEXT
    level, hour, minute = protocol.LEVEL, 3_600_000_000, 60_000_000
    for name, value in (
        ("Predicted clicks that speak for no change", f"{level.prior}"),
        ("Outcomes lose half of their weight in", f"{level.half_life_us // hour} hours"),
        ("An outcome counts, click or not", f"{level.delay_us // hour} hours after the ad"),
        ("The level changes every", f"{level.step_us // minute} minutes"),
    ):
        assert f"| {name} | {value} |" in TEXT


def test_the_text_names_the_test_days() -> None:
    october = [facts["test"] for facts in CAMPAIGNS.values() if facts["season"] == 3]
    days = ", ".join(
        f"{date.fromisoformat(first).day} to {date.fromisoformat(last).day}" for first, last in october
    )
    assert f"| **Test** | **13 to 15 June** | **{days} October** |" in TEXT


def test_every_test_day_comes_after_all_days_that_chose_something() -> None:
    for period in (SETTINGS_DAYS, *MEASURED_DAYS):
        for campaign in period.campaigns:
            assert period.last < date.fromisoformat(CAMPAIGNS[campaign]["test"][0])


def test_the_text_names_the_strategies_from_simple_to_complex() -> None:
    table = TEXT[TEXT.index("| Strategy | What it bids |") :].split("\n\n")[0]
    first = [row.split("|")[1].strip() for row in table.splitlines()[2:]]
    assert [name.replace("**", "").removesuffix(" (used)").lower() for name in first] == list(
        bidding.STRATEGIES
    )
    used = [name for name in first if name.endswith("(used)")]
    assert used == [f"**{protocol.STRATEGY.capitalize()}** (used)"]


def test_the_text_names_the_settings_of_the_bids() -> None:
    half, eighth, small = bidding.BUDGETS
    assert f"**Budget.** {half}, {eighth} and {small} of what the campaign usually spent" in LINES
    assert f"With {bidding.MAIN_BUDGET} of the usual cost, on the days" in LINES
    first, second, third, *_, last = bidding.FIXED_BIDS
    assert f"the one of {first}, {second}, {third} and so on up to {last}" in LINES
    (strength, limit), strengths = protocol.PACE, sorted({pace[0] for pace in bidding.PACES})
    assert f"to the power of {strength:g}, but never by more than {limit:g} or less than 1/{limit:g}" in LINES
    assert f"chosen from {strengths[0]:g}, {strengths[1]:g} and {strengths[2]:g}" in LINES
    assert protocol.PACE in bidding.PACES
    assert bids.CHECKS == 1000
    assert "After every thousandth of the usual requests" in LINES
    assert f"At least {bids._STILL_TO_COME:.0%} of the requests are always expected" in LINES
    price = protocol.PRICE_EVIDENCE
    assert f"times (price / 104) to the power of {price.power:g}" in LINES
    assert price.factor(np.array(104.0)) == pytest.approx(1)


def test_the_text_names_the_published_sizes_of_the_test() -> None:
    sizes = []
    for part in ("test", "training"):
        first, last = (date.fromisoformat(day) for day in CAMPAIGNS["1458"][part])
        ads = CAMPAIGNS["1458"]["published"][part]["ads"] / ((last - first).days + 1)
        sizes.append(f"{round(ads / 1000)},000")
    assert f"{sizes[0]} were published for a test day and {sizes[1]} for a training day" in LINES
    clicks = sum(facts["published"]["test"]["clicks"] for facts in CAMPAIGNS.values())
    assert f"The test days have {clicks:,} clicks" in LINES


def test_the_results_on_earlier_days_led_to_these_settings() -> None:
    models = json.loads((ROOT / "results" / "click-models.json").read_text())["result"]
    assert models["choice"] == protocol.CLICK_MODEL
    for name, tried in models["settings"].items():
        chosen = next(each for each in tried if each["chosen"])
        fixed = json.loads(json.dumps(asdict(protocol.MODELS[name])))
        assert {setting: chosen[setting] for setting in fixed} == fixed
    found = json.loads((ROOT / "results" / "bids.json").read_text())["result"]
    assert found["choice"] == protocol.STRATEGY
    pace = next(each for each in found["pace"] if each["chosen"])
    assert (pace["strength"], pace["limit"]) == protocol.PACE
    assert found["price"]["power"] == pytest.approx(protocol.PRICE_EVIDENCE.power, abs=0.001)
    assert round(found["price"]["right_at"]) == 104
    for budget, gains in found["smallest_gain_seen_by_the_test"].items():
        pairs = ("linear bid over fixed bid", "paced bid over fixed bid", "paced bid over linear bid")
        assert f"| {budget} | " + " | ".join(f"{gains[pair]:.0%}" for pair in pairs) + " |" in TEXT
