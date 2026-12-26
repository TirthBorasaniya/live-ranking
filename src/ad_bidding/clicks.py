"""What a click model knows about an ad, and since when.

Facts are text, as the models in ``live_ranking.learning`` read them. The numbers say how the site and the
slot of an ad did before a certain moment. For ads that a model learns from, this is the midnight before. For
ads that it is measured on, it is the start of the measured days: from then on the counters stand still,
because a bidder only learns from ads that it buys.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

import duckdb
import pyarrow as pa

from ad_bidding import events
from ad_bidding.dataset import AHEAD_US
from live_ranking.features import batch
from live_ranking.features.definitions import Definitions
from live_ranking.learning.facts import Floats

# Ads without a click are plenty. A model learns from every tenth of them, which then counts for ten.
ONE_IN: Final = 10
ROWS_AT_ONCE: Final = 500_000
OUTCOME_AFTER_US: Final = events.CLICK_KNOWN_AFTER // timedelta(microseconds=1)
# The first name whose pattern occurs in the user agent. The order matters: most browsers also name others.
SYSTEMS: Final = {
    "android": "android",
    "ios": "iphone|ipad|ipod",
    "windows phone": "windows phone",
    "windows xp": "windows nt 5.1|windows xp",
    "windows vista": "windows nt 6.0",
    "windows 7": "windows nt 6.1",
    "windows 8": "windows nt 6.[23]",
    "windows": "windows",
    "mac": "mac os|macintosh",
    "linux": "linux",
}
BROWSERS: Final = {
    "sogou": "metasr",
    "maxthon": "maxthon",
    "theworld": "theworld",
    "360": "360se|360ee",
    "tencent": "qqbrowser|tencenttraveler|qqdownload",
    "liebao": "lbbrowser",
    "firefox": "firefox",
    "opera": "opera",
    **{f"ie {version}": f"msie {version}" for version in (6, 7, 8, 9)},
    "ie": "msie|trident",
    "chrome": "chrome",
    "safari": "safari",
}
FACTS: Final = {
    "campaign": "campaign",
    "exchange": "exchange",
    "size": "width || 'x' || height",
    "visibility": "visibility",
    "format": "format",
    "site": "site",
    "slot": "slot",
    "system": "system",
    "browser": "browser",
    "floor": "(floor_price // 10)::VARCHAR",
}
_COUNTERS: Final = ("site_ads_7d", "site_clicks_7d", "slot_ads_7d", "slot_clicks_7d")
# A site or slot without a past is treated as if it had shown 3,000 ads with the usual two clicks.
NUMBERS: Final = {
    "site_ads": "site_ads_7d",
    "slot_ads": "slot_ads_7d",
    "site_rate": "(site_clicks_7d + 2) / (site_ads_7d + 3000)",
    "slot_rate": "(slot_clicks_7d + 2) / (slot_ads_7d + 3000)",
    "floor_price": "floor_price",
}


@dataclass(frozen=True, slots=True)
class Period:
    """Some days of some campaigns. A model for them may learn from everything that was known before."""

    name: str
    campaigns: tuple[str, ...]
    first: date
    last: date

    @property
    def rows(self) -> str:
        names = ", ".join(f"'{campaign}'" for campaign in self.campaigns)
        return f"campaign IN ({names}) AND day BETWEEN DATE '{self.first}' AND DATE '{self.last}'"


def prepare(con: duckdb.DuckDBPyConnection, periods: Sequence[Period], offered: str = "ads") -> None:
    """Work out the facts of every ad, and how all sites and slots did before each moment that is needed.

    ``offered`` holds the ads of the periods, if they are not among the ads that a model may learn from.
    """
    name_agents(con, offered)
    events.prepare(con)
    asked = " UNION ".join(
        [
            "SELECT day AS asked, site, slot FROM ads",
            *(f"SELECT DATE '{each.first}', site, slot FROM {offered} WHERE {each.rows}" for each in periods),
        ]
    )
    con.execute(f"""CREATE OR REPLACE TABLE requests AS
        SELECT row_number() OVER () AS id, {_midnight("asked")} AS time_us, * FROM ({asked})""").fetchall()
    chosen = tuple(feature for feature in events.DEFINITIONS.features if feature.name in _COUNTERS)
    batch.compute(con, Definitions(chosen), into="counted")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE history AS
        SELECT asked, site AS asked_site, slot AS asked_slot, {", ".join(_COUNTERS)}
        FROM requests JOIN counted USING (id)""").fetchall()
    con.execute("DROP TABLE counted")


def name_agents(con: duckdb.DuckDBPyConnection, offered: str = "ads") -> None:
    """Create ``agents``, with the system and the browser of every user agent. ``service`` does it live."""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE agents AS
        SELECT user_agent, {_named(SYSTEMS)} AS system, {_named(BROWSERS)} AS browser
        FROM (SELECT user_agent FROM ads UNION SELECT user_agent FROM {offered})
        WHERE user_agent IS NOT NULL""").fetchall()


def learning_rows(con: duckdb.DuckDBPyConnection, until: date) -> tuple[pa.Table, Floats, Floats]:
    """Return what a model may learn from that starts on the day ``until``: rows, clicks and weights.

    A click that was not known by then does not count as one. The rows also have the time and the price of
    each ad, from which a bidder learns how much a bid spends.
    """
    known = f"clicked AND {events.CLICK_KNOWN_US} < {_midnight(f"DATE '{until}'")}"
    table = con.sql(f"""
        SELECT {_COLUMNS}, known::DOUBLE AS happened,
            (CASE WHEN known THEN 1 ELSE {ONE_IN} END)::DOUBLE AS weight, time_us, day, price
        FROM (SELECT *, day AS until, {known} AS known FROM ads WHERE day < DATE '{until}') {_JOINED}
        WHERE known OR hash(bid_id, 1) % {ONE_IN} = 0
        ORDER BY time_us, bid_id""").to_arrow_table()
    return table, table["happened"].to_numpy(), table["weight"].to_numpy()


def measured_rows(con: duckdb.DuckDBPyConnection, period: Period, offered: str = "ads") -> Iterator[pa.Table]:
    """Return all ads of a period in portions and in their order, with what a report needs besides the facts.

    ``in_time`` says whether the click was known when the outcome of the ad is counted, two hours later. The
    test files do not name the time of a click. There, all of them count as in time.
    """
    in_time = f"clicked AND coalesce({events.CLICK_KNOWN_US}, time_us) <= time_us + {OUTCOME_AFTER_US}"
    yield from con.sql(f"""
        SELECT {_COLUMNS}, clicked::DOUBLE AS happened, ({in_time})::DOUBLE AS in_time,
            time_us, day, hour, price, (hash(viewer) % 1000)::BIGINT AS people
        FROM (SELECT *, DATE '{period.first}' AS until FROM {offered} WHERE {period.rows}) {_JOINED}
        ORDER BY time_us, bid_id""").to_arrow_reader(ROWS_AT_ONCE)


_COLUMNS: Final = ", ".join(
    [
        *(f"{sql} AS {name}" for name, sql in FACTS.items()),
        *(f"({sql})::FLOAT AS {name}" for name, sql in NUMBERS.items()),
    ]
)
_JOINED: Final = """
LEFT JOIN agents USING (user_agent) LEFT JOIN history
ON asked = until AND asked_site IS NOT DISTINCT FROM site AND asked_slot IS NOT DISTINCT FROM slot
"""


def _named(patterns: Mapping[str, str]) -> str:
    cases = " ".join(
        f"WHEN regexp_matches(user_agent, '(?i){pattern}') THEN '{name}'"
        for name, pattern in patterns.items()
    )
    return f"CASE {cases} ELSE 'other' END"


def _midnight(day: str) -> str:
    return f"(epoch_us({day}::TIMESTAMP) - {AHEAD_US})"
