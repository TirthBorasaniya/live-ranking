"""Made-up ad logs in the format of the real ones."""

import bz2
import os
import random
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from ad_bidding import dataset

needs_real_logs = pytest.mark.skipif("AD_BIDDING_DATA" not in os.environ, reason="needs the real ad logs")
COLUMNS = (
    "bid_id", "timestamp", "log_type", "viewer", "user_agent", "ip", "region", "city", "exchange", "site",
    "url", "anonymous_url", "slot", "width", "height", "visibility", "format", "floor_price", "creative",
    "bid_price", "price", "landing_page", "campaign", "tags",
)  # fmt: skip
USUAL: dict[str, Any] = {
    "log_type": 1, "user_agent": "Mozilla/5.0 (made up)", "ip": "192.0.2.*", "region": 1, "city": 2,
    "exchange": 1, "site": "site-1", "url": "null", "anonymous_url": "null", "slot": "slot-1", "width": 300,
    "height": 250, "visibility": "FirstView", "format": "Fixed", "floor_price": 5, "creative": "creative-1",
    "bid_price": 300, "price": 70, "landing_page": "null", "campaign": "1458", "tags": "10006,10024",
}  # fmt: skip


def ad(bid_id: str, timestamp: str, viewer: str = "viewer-1", **values: Any) -> dict[str, Any]:
    return USUAL | {"bid_id": bid_id, "timestamp": timestamp, "viewer": viewer} | values


def write_log(path: Path, rows: Iterable[dict[str, Any]], extra: Iterable[str] = ()) -> None:
    lines = ["\t".join(str(row[name]) for name in (*COLUMNS, *extra)) for row in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bz2.compress("".join(line + "\n" for line in lines).encode()))


def store_training_days(folder: Path) -> Path:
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
                    f"{text}{n // 5:02}{12 * (n % 5):02}00000",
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
            write_log(folder / name.format(kind), chosen)
    dataset.store(folder, folder / "ads", [name.format(kind) for name in logs for kind in ("imp", "clk")])
    return folder / "ads"
