"""Made-up ad logs in the format of the real ones."""

import bz2
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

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
