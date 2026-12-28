"""The rules for the ranker: the days, what one day of history covers, and whether the text says the same."""

import inspect
from dataclasses import asdict
from pathlib import Path
from typing import cast

import duckdb
import pytest

from live_ranking.events import to_us
from live_ranking.feed.popular import HALF_LIFE, MIN_LIKERS
from live_ranking.learning.measures import GROUPS, interval
from live_ranking.ranking.events import COUNTERS, DEFINITIONS, load
from live_ranking.ranking.methods import CHOICES, LENGTH, SharedLikes
from live_ranking.ranking.protocol import (
    CASE_HOURS,
    DAY,
    FOUND_AMONG,
    HISTORY_DAY,
    HOUR_US,
    LEARNING_DAYS,
    LOOK_BACK_US,
    MANY_LIKES,
    READERS_PERCENT,
    SEEN_FIRST,
    SETTINGS_DAY,
    STORED_AFTER_US,
    TEST_DAY,
    Sealed,
)
from live_ranking.storage.store import HOUR, Store
from tests.memory import MemoryStore

DAYS = [HISTORY_DAY, *LEARNING_DAYS, SETTINGS_DAY, TEST_DAY]
TEXT = (Path(__file__).parents[1] / "docs" / "ranker-protocol.md").read_text()
LINES = " ".join(TEXT.split())
MINUTE_US = HOUR_US // 60


def test_nothing_reads_the_test_day() -> None:
    con, store = duckdb.connect(), cast(Store, MemoryStore([]))
    load(con, store, TEST_DAY - HOUR, TEST_DAY)
    for start, end in (
        (TEST_DAY - HOUR, TEST_DAY + HOUR),
        (TEST_DAY, TEST_DAY + DAY),
        (TEST_DAY + 23 * HOUR, TEST_DAY + 25 * HOUR),
    ):
        with pytest.raises(Sealed, match="11 December 2026 is the test day"):
            load(con, store, start, end)
    load(con, store, TEST_DAY + DAY, TEST_DAY + DAY + HOUR)


def test_the_days_follow_each_other_and_no_case_ends_in_the_next_day() -> None:
    assert [day - HISTORY_DAY for day in DAYS] == [DAY * number for number in range(5)]
    assert (CASE_HOURS.stop + 1) * HOUR == DAY


def test_the_history_day_covers_every_counter_of_the_first_case() -> None:
    def oldest(hour: int) -> int:
        stored = (to_us(LEARNING_DAYS[0]) + hour * HOUR_US - STORED_AFTER_US) // HOUR_US * HOUR_US
        return min((stored // each.step_us - each.steps) * each.step_us for each in COUNTERS.features)

    assert oldest(CASE_HOURS.start) >= to_us(HISTORY_DAY)
    assert oldest(CASE_HOURS.start - 1) < to_us(HISTORY_DAY), "the first hour of a day needs more"


def test_only_one_counter_looks_back_further_than_a_day() -> None:
    left_out = set(DEFINITIONS.features) - set(COUNTERS.features)
    assert {each.name for each in left_out} == {"reader_author_likes_7d"}
    assert "reader_author_likes_24h" in {each.name for each in COUNTERS.features}


def test_the_text_names_the_days() -> None:
    history, first, second, settings, test = (f"{day:%A} {day.day}" for day in DAYS)
    assert f"{len(DAYS)} days of {TEST_DAY:%B %Y}".replace("5", "Five") in LINES
    assert f"| {history} | History only |" in TEXT
    assert f"| {first} and {second} | Models learn |" in TEXT
    assert f"| {settings} | All settings are chosen |" in TEXT
    assert f"| **{test}** | **Test** |" in TEXT


def test_the_text_names_the_rules() -> None:
    assert f"{READERS_PERCENT}% of the readers are drawn" in LINES
    assert f"Cases begin between {CASE_HOURS.start:02}:00 and {CASE_HOURS.stop - 1}:59" in LINES
    hours, delay = LOOK_BACK_US // HOUR_US, STORED_AFTER_US // MINUTE_US
    assert f"Everything about a case was known before it and is at most {hours} hours old" in LINES
    assert (
        f"An hour is stored {delay} minutes after its end, so they are {delay} to {delay + 60} minutes"
        in LINES
    )
    assert f"fewer than {MANY_LIKES}, or {MANY_LIKES} and more" in LINES
    half_life = f"{HALF_LIFE.total_seconds() / 3600:g}"
    assert f"half of its weight every {half_life} hours, and a post needs {MIN_LIKERS} likes" in LINES
    assert f"If this finds fewer than {LENGTH} posts, popular ones follow." in LINES
    assert f"**NDCG at {SEEN_FIRST}** decides." in LINES
    assert f"**Recall at {FOUND_AMONG}** is reported next to it" in LINES
    rounds = inspect.signature(interval).parameters["rounds"].default
    assert f"Readers are drawn again {rounds:,} times in {GROUPS:,} groups" in LINES


def test_the_text_names_the_settings_to_choose_from() -> None:
    first, rows = asdict(SharedLikes()), []
    for name, values in CHOICES.items():
        assert first[name] in values
        rows.append(", ".join(f"**{value:g}**" if value == first[name] else f"{value:g}" for value in values))
    table = TEXT[TEXT.index("| Setting | Values |") :].split("\n\n")[0].splitlines()[2:]
    assert [row.split(" | ")[1].removesuffix(" |").removesuffix(" hours") for row in table] == rows
    assert set(first) - set(CHOICES) == {"likers", "look_back_h"}
