"""What is fixed before the test day is opened. docs/ranker-protocol.md explains it."""

from datetime import UTC, datetime, timedelta
from typing import Final

from live_ranking.features.definitions import UNITS_US

HOUR_US: Final = UNITS_US["h"]
DAY: Final = timedelta(days=1)

HISTORY_DAY: Final = datetime(2026, 12, 7, tzinfo=UTC)
LEARNING_DAYS: Final = (datetime(2026, 12, 8, tzinfo=UTC), datetime(2026, 12, 9, tzinfo=UTC))
SETTINGS_DAY: Final = datetime(2026, 12, 10, tzinfo=UTC)
TEST_DAY: Final = datetime(2026, 12, 11, tzinfo=UTC)

# The first hour would need the hour before the history day, and the last one ends in the next day.
CASE_HOURS: Final = range(1, 23)
READERS_PERCENT: Final = 5
# The first places of a list that count for recall, and for the NDCG, by which lists are chosen.
FOUND_AMONG: Final = 100
SEEN_FIRST: Final = 30
# The ranker does without the two towers if this costs it less than this share of its NDCG.
WORTH_KEEPING: Final = 0.02
# With fewer likes in the last day, a reader counts as one with few likes.
MANY_LIKES: Final = 5
# Nothing older than this counts, seen from the case or from the last stored hour.
LOOK_BACK_US: Final = 24 * HOUR_US
# An hour is stored and ranked by then.
STORED_AFTER_US: Final = 10 * UNITS_US["m"]


class Sealed(Exception):
    """Something asked for the test day before the final test."""


def check_open(start: datetime, end: datetime) -> None:
    """Raise if [start, end) reaches into the test day."""
    if start < TEST_DAY + DAY and end > TEST_DAY:
        raise Sealed(f"{TEST_DAY:%d %B %Y} is the test day, which only the final test may read")
