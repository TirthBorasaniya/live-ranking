"""The user tags give the clicks away. The check must see that, and must not see it where it is not."""

import os
import random
from pathlib import Path
from typing import Any

import pytest

from ad_bidding import dataset, leak
from tests.ad_logs import ad, needs_real_logs, write_log


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """Two campaigns with random clicks. In season 2 every viewer who ever clicks has a tag, on all days.

    In season 3 every ad has a tag of its own, which only looks useful to a check that has seen its click.
    """
    random.seed(7)
    names = []
    for part, campaign, month, days in (
        ("training2nd", "1458", "201306", (6, 12)),
        ("training3rd", "2821", "201310", (21, 22)),
    ):
        clickers = {f"viewer-{n}" for n in range(60)}
        for day in days:
            ads, clicks = [], []
            for n in range(1500):
                viewer = f"viewer-{n % 750}"
                clicked = viewer in clickers and random.random() < 0.7
                known = viewer in clickers if part == "training2nd" else random.random() < 0.1
                tags = f"10006,{'99' if known else '10024'},{0 if part == 'training2nd' else f'{day}-{n}'}"
                row = ad(
                    f"{part}-{day}-{n}",
                    f"{month}{day:02}10{n % 60:02}00000",
                    viewer,
                    campaign=campaign,
                    tags=tags,
                )
                ads.append(row | {"site": f"site-{random.randrange(5)}"})
                clicks += [row] if clicked else []
            for kind, rows in (("imp", ads), ("clk", clicks)):
                names.append(f"{part}/{kind}.{month}{day:02}.txt.bz2")
                write_log(tmp_path / names[-1], rows)
    dataset.store(tmp_path, tmp_path / "ads", names)
    return tmp_path / "ads"


def test_tags_written_after_the_clicks_are_exposed(folder: Path) -> None:
    found = leak.report(folder)
    assert found["profiles"]["season 2"] == {
        "viewers_with_ads_on_several_days": 750,
        "share_with_unchanged_tags": 1,
    }
    campaign = found["campaigns"]["1458"]
    assert campaign["strongest_tag"]["tag"] == "99"
    assert campaign["strongest_tag"]["share_of_clicks"] == 1
    assert campaign["auc"]["tags"] > 0.95
    assert 0.4 < campaign["auc"]["context"] < 0.6, "the site says nothing about a click here"


def test_harmless_tags_are_not_accused(folder: Path) -> None:
    found = leak.report(folder)
    assert found["profiles"]["season 3"]["share_with_unchanged_tags"] == 0
    assert 0.4 < found["campaigns"]["2821"]["auc"]["tags"] < 0.6


@needs_real_logs
def test_the_real_tags_give_the_clicks_away() -> None:
    found: dict[str, Any] = leak.report(Path(os.environ["AD_BIDDING_DATA"]) / "ads")
    assert found["profiles"]["season 2"]["share_with_unchanged_tags"] > 0.999
    assert found["profiles"]["season 3"]["share_with_unchanged_tags"] < 0.5
    leaking = [name for name, facts in found["campaigns"].items() if facts["auc"]["tags"] > 0.9]
    assert leaking == ["1458", "3358", "3427", "3476"]
    for name in leaking:
        assert found["campaigns"][name]["auc"]["context"] < 0.75
        tag = found["campaigns"][name]["strongest_tag"]
        assert tag["click_rate_with"] > 10 * tag["click_rate_without"]
    assert all(found["campaigns"][name]["auc"]["tags"] < 0.55 for name in ("2259", "2261", "2821", "2997"))
