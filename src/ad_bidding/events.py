"""Turns the ad logs into the events and requests that the feature engines read."""

from datetime import timedelta
from pathlib import Path
from typing import Final

import duckdb

from live_ranking.features.definitions import Definitions

DEFINITIONS: Final = Definitions.load(Path(__file__).with_name("features.toml"))
# Season 3 gives a click the time of its ad. In season 2, 99% of the clicks came within this time.
CLICK_KNOWN_AFTER: Final = timedelta(hours=2)
CLICK_KNOWN_US: Final = f"""
CASE WHEN season = 2 THEN click_us ELSE time_us + {CLICK_KNOWN_AFTER // timedelta(microseconds=1)} END
"""
_KEYS: Final = "campaign, creative, site, slot, viewer"


def prepare(con: duckdb.DuckDBPyConnection, ads: str = "ads") -> None:
    """Create ``events`` and ``requests``. Every ad was a request, and then an event for later requests."""
    con.execute(f"""CREATE OR REPLACE TABLE requests AS
        SELECT row_number() OVER (ORDER BY time_us, bid_id) AS id, bid_id, time_us, {_KEYS}
        FROM {ads}""").fetchall()
    con.execute(f"""CREATE OR REPLACE VIEW events AS
        SELECT 'ad' AS event, time_us, time_us AS counted_us, 1 AS sign, price::BIGINT AS price, {_KEYS}
        FROM {ads}
        UNION ALL
        SELECT 'click', known_us, known_us, 1, 0, {_KEYS} FROM (
            SELECT *, {CLICK_KNOWN_US} AS known_us FROM {ads} WHERE clicked
        )""")
