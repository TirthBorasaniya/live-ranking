"""Checks a stored hour against a second, independent reading of the same hour."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

import duckdb

from live_ranking.events import Source, to_us
from live_ranking.rows import HourRows
from live_ranking.storage.current import DUCKDB
from live_ranking.storage.schema import RECORDS
from live_ranking.storage.store import HOUR, Store, horizon

# Hosts stamp events with their own clocks, so records near the edges of the hour may fall outside it.
EDGE: Final = timedelta(minutes=2)
MAX_DIFFERENCE: Final = 0.01
TABLES: Final = ("posts", "likes", "reposts")


@dataclass(frozen=True, slots=True)
class Comparison:
    """Record counts only. ``difference`` is the larger share of records that one side lacks."""

    stored: int
    other: int
    missing_here: int
    missing_there: int

    @property
    def difference(self) -> float:
        return max(self.missing_here / max(1, self.other), self.missing_there / max(1, self.stored))

    @property
    def matches(self) -> bool:
        return self.stored > 0 and self.other > 0 and self.difference <= MAX_DIFFERENCE


def compare_hour(store: Store, source: Source, hour: datetime, length: timedelta = HOUR) -> Comparison:
    """Read the start of ``hour`` from ``source`` and count the records that only one side has.

    Records that either side knows to be deleted are left out: each side drops those at its own time.
    """
    rows = HourRows(hour)
    for event in source.events(rows.start_us, to_us(hour + length)):
        rows.add(event)
    other = rows.finish()
    through = max(hour + HOUR, horizon(store.ledger(), hour))
    con = duckdb.connect(config=DUCKDB)
    try:
        for name in TABLES:
            con.register(f"mine_{name}", store.stored(name, hour, hour + HOUR))
            con.register(f"theirs_{name}", other[name])
        con.register("mine_deletes", store.stored("deletes", hour, through))
        con.register("theirs_deletes", other["deletes"])
        gone = " UNION ".join(
            f"SELECT did, rkey, collection FROM {side}_deletes" for side in ("mine", "theirs")
        )
        keys = {
            side: " UNION ALL ".join(
                f"SELECT did, rkey, '{RECORDS[name]}' AS collection, seen_at FROM {side}_{name}"
                for name in TABLES
            )
            for side in ("mine", "theirs")
        }
        first, last = hour + EDGE, hour + length - EDGE

        def count(side: str, against: str | None) -> int:
            query = f"SELECT count(*) FROM ({keys[side]}) k ANTI JOIN ({gone}) USING (did, rkey, collection)"
            if against:
                query += f" ANTI JOIN ({keys[against]}) o USING (did, rkey, collection)"
            query += " WHERE k.seen_at >= $first AND k.seen_at < $last"
            ((found,),) = con.execute(query, {"first": first, "last": last}).fetchall()
            return int(found)

        return Comparison(
            count("mine", None), count("theirs", None), count("theirs", "mine"), count("mine", "theirs")
        )
    finally:
        con.close()
