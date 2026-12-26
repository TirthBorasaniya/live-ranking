"""The protocol in the code and the one in the documentation must say the same."""

from datetime import date
from pathlib import Path

from ad_bidding import protocol
from ad_bidding.compare import KINDS, MEASURED_DAYS, RULES, SETTINGS_DAYS
from ad_bidding.dataset import CAMPAIGNS

TEXT = (Path(__file__).parents[1] / "docs" / "ads-protocol.md").read_text()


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
