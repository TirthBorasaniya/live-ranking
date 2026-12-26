"""Ads and clicks as events for the feature engines, and what the ads module may not touch."""

import os
from datetime import timedelta
from pathlib import Path

from ad_bidding import dataset, leak
from ad_bidding.events import CLICK_KNOWN_AFTER, DEFINITIONS, prepare
from live_ranking.features import batch
from tests.ad_logs import ad, needs_real_logs, write_log

SECOND = "training2nd/imp.20130606.txt.bz2", "training2nd/clk.20130606.txt.bz2"
THIRD = "training3rd/imp.20131021.txt.bz2", "training3rd/clk.20131021.txt.bz2"


def test_a_click_counts_from_the_moment_it_was_known(tmp_path: Path) -> None:
    """The second ad was clicked half an hour later. In season 3, a click has the time of its ad."""
    for (ads, clicks), day, campaign in ((SECOND, "20130606", "1458"), (THIRD, "20131021", "2821")):
        rows = [
            ad(f"{campaign} {time}", f"{day}{time}00000", campaign=campaign, price=10)
            for time in ("0800", "0900", "0915", "1000", "1100", "1200")
        ]
        clicked = rows[1] if campaign == "2821" else rows[1] | {"timestamp": f"{day}093000000"}
        write_log(tmp_path / ads, rows)
        write_log(tmp_path / clicks, [clicked])
    dataset.store(tmp_path, tmp_path / "ads", [*SECOND, *THIRD])
    with dataset.open_training(tmp_path / "ads") as con:
        prepare(con)
        batch.compute(con, DEFINITIONS)
        found = con.execute(
            "SELECT bid_id, slot_ads_24h, slot_paid_24h, viewer_waited_24h, slot_clicks_24h"
            " FROM requests JOIN features USING (id) ORDER BY id"
        ).fetchall()
    waited = [None, 3600.0, 900.0, 2700.0, 3600.0, 3600.0]
    assert [row[1:4] for row in found] == 2 * [(n, 10 * n, waited[n]) for n in range(6)]
    assert [(row[0], row[4]) for row in found if row[4]] == [
        ("1458 1000", 1),
        ("1458 1100", 1),
        ("1458 1200", 1),
        ("2821 1200", 1),
    ]


def test_no_feature_uses_the_user_tags() -> None:
    assert DEFINITIONS.keys == ("campaign", "creative", "site", "slot", "viewer")
    assert DEFINITIONS.values == ("price",)
    code = Path(leak.__file__).parent.glob("*.py")
    assert {file.name for file in code if "tags/" in file.read_text()} == {"dataset.py", "leak.py"}


def test_shared_code_does_not_know_the_ads_module() -> None:
    shared = Path(batch.__file__).parents[1]
    assert not [file for file in shared.rglob("*.py") if "ad_bidding" in file.read_text()]


@needs_real_logs
def test_the_real_clicks_come_soon_and_have_no_time_in_season_3() -> None:
    with dataset.open_training(Path(os.environ["AD_BIDDING_DATA"]) / "ads") as con:
        delays = con.execute("""SELECT season, quantile_disc(click_us - time_us, 0.99) FROM ads
            WHERE clicked GROUP BY season ORDER BY season""").fetchall()
    assert [season for season, _ in delays] == [2, 3]
    assert timedelta(hours=1) < timedelta(microseconds=delays[0][1]) < CLICK_KNOWN_AFTER
    assert delays[1][1] == 0
