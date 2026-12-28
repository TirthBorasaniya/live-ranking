"""The rules for the ranker: the days, what one day of history covers, and whether the text says the same."""

import inspect
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import duckdb
import pytest

from live_ranking.events import to_us
from live_ranking.feed.popular import HALF_LIFE, MIN_LIKERS
from live_ranking.learning.measures import GROUPS, interval
from live_ranking.ranking import chosen, towers
from live_ranking.ranking.choose import FRESH_PERCENT, OTHERS, TEACHERS_PERCENT
from live_ranking.ranking.events import COUNTERS, DEFINITIONS, load
from live_ranking.ranking.freshness import LATE_US
from live_ranking.ranking.methods import (
    AUTHOR_CHOICES,
    CHOICES,
    LENGTH,
    POPULAR,
    KnownAuthors,
    SharedLikes,
)
from live_ranking.ranking.models import KINDS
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
    WORTH_KEEPING,
    Sealed,
)
from live_ranking.ranking.ranker import (
    AUTHORS,
    COUNTER_NAMES,
    EACH,
    FACTS,
    NUMBERS,
    SHARED,
    TOWERS,
    numbers_from,
)
from live_ranking.storage.store import HOUR, Store
from tests.memory import MemoryStore

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

DAYS = [HISTORY_DAY, *LEARNING_DAYS, SETTINGS_DAY, TEST_DAY]
ROOT = Path(__file__).parents[1]
TEXT = (ROOT / "docs" / "ranker-protocol.md").read_text()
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
    load(con, store, TEST_DAY, TEST_DAY + DAY, sealed=False)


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
    assert f"If a method finds fewer than {LENGTH} posts, popular ones follow." in LINES
    assert f"**NDCG at {SEEN_FIRST}** decides." in LINES
    assert f"**Recall at {FOUND_AMONG}** is reported next to it" in LINES
    rounds = inspect.signature(interval).parameters["rounds"].default
    assert f"Readers are drawn again {rounds:,} times in {GROUPS:,} groups" in LINES


@pytest.mark.parametrize(
    ("method", "start", "choices"),
    [
        ("Known authors", KnownAuthors(), AUTHOR_CHOICES),
        ("People who liked the same posts", SharedLikes(), CHOICES),
        ("Two towers", towers.Settings(), towers.CHOICES),
    ],
)
def test_the_text_names_the_settings_to_choose_from(
    method: str, start: "DataclassInstance", choices: Mapping[str, Sequence[float]]
) -> None:
    first, rows = asdict(start), []
    for name, values in choices.items():
        assert first[name] in values
        rows.append(", ".join(f"**{value:g}**" if value == first[name] else f"{value:g}" for value in values))
    text = TEXT[TEXT.index(f"**{method}.**") :]
    table = text[text.index("| Setting | Values |") :].split("\n\n")[0].splitlines()[2:]
    assert [row.split(" | ")[1].removesuffix(" |").removesuffix(" hours") for row in table] == rows


@pytest.mark.parametrize(
    ("file", "settings", "choices"),
    [
        ("known-authors", chosen.KNOWN_AUTHORS, AUTHOR_CHOICES),
        ("shared-likes", chosen.SHARED_LIKES, CHOICES),
        ("towers", chosen.TOWERS, towers.CHOICES),
    ],
)
def test_the_results_of_the_settings_day_led_to_the_chosen_settings(
    file: str, settings: "DataclassInstance", choices: Mapping[str, Sequence[float]]
) -> None:
    found = json.loads((ROOT / "results" / f"ranker-{file}.json").read_text())["result"]
    assert found["day"] == SETTINGS_DAY.date().isoformat()
    assert found["chosen"] == asdict(settings)
    assert [(each["setting"], each["value"]) for each in found["tried"]] == [
        (name, value) for name, values in choices.items() for value in values
    ]


def test_the_results_of_the_settings_day_led_to_the_chosen_ranker() -> None:
    found = json.loads((ROOT / "results" / "ranker-models.json").read_text())["result"]
    assert found["day"] == SETTINGS_DAY.date().isoformat()
    assert found["comparison"]["choice"] == chosen.RANKER
    assert list(found["tried"]) == [kind.name for kind in KINDS]
    for kind in KINDS:
        tried = found["tried"][kind.name]
        assert [each["settings"] for each in tried] == [
            json.loads(json.dumps(asdict(settings))) for settings in kind.settings
        ]
    (best,) = (each["settings"] for each in found["tried"][chosen.RANKER] if each["chosen"])
    settings = asdict(chosen.RANKER_SETTINGS) | {"numbers": NUMBERS}
    assert best == json.loads(json.dumps(settings))


def test_the_ranker_does_without_the_towers_if_it_loses_little() -> None:
    found = json.loads((ROOT / "results" / "ranker-without-towers.json").read_text())["result"]
    assert found["day"] == SETTINGS_DAY.date().isoformat()
    ndcg = [each["ndcg"]["value"] for each in found["readers"]["all"]["methods"].values()]
    assert found["left_out"] == (1 - ndcg[1] / ndcg[0] < WORTH_KEEPING) == (TOWERS not in chosen.SOURCES)
    assert chosen.SOURCES == {SHARED: chosen.SHARED_LIKES, AUTHORS: chosen.KNOWN_AUTHORS}
    assert chosen.RANKER_SETTINGS.numbers == numbers_from([POPULAR, SHARED, AUTHORS])


def _measured(file: str, *parts: str) -> dict[str, Any]:
    """Return what a part of a results file says about each method, for all readers."""
    found = json.loads((ROOT / "results" / f"ranker-{file}.json").read_text())["result"]
    for part in (*parts, "readers", "all", "methods"):
        found = found[part]
    return dict(found)


def test_the_text_names_the_results_of_the_settings_day() -> None:
    methods = _measured("models", "comparison") | _measured("freshness", "comparison")
    assert len(methods) == 10
    for name, measured in methods.items():
        ndcg, recall = (measured[measure]["value"] for measure in ("ndcg", "recall"))
        row = rf"\| (\*\*)?(ranker: )?{name}( \(chosen\)\*\*)? \| {ndcg:.4f} \| {recall:.1%} \|"
        assert len(re.findall(row, TEXT, re.IGNORECASE)) == 1, name


def test_the_rehearsal_finds_the_same_as_the_runs_on_the_settings_day() -> None:
    rehearsed, models = _measured("rehearsal", "order"), _measured("models", "comparison")
    assert list(rehearsed) == ["popular", "known authors", "people who liked the same posts", "ranker"]
    for name in list(rehearsed)[:3]:
        for measure in ("ndcg", "recall"):
            assert rehearsed[name][measure] == pytest.approx(models[name][measure])
    ranker = _measured("without-towers")["without the two towers"]
    assert rehearsed["ranker"]["ndcg"] == pytest.approx(ranker["ndcg"])
    assert rehearsed["ranker"]["recall"] == pytest.approx(ranker["recall"])


def test_the_text_names_the_smallest_gains_that_the_test_can_show() -> None:
    order, fresh = _measured("rehearsal", "order"), _measured("rehearsal", "freshness")
    for question, gain in (
        (
            "1. Ranker over people who liked the same posts",
            order["ranker"]["more_ndcg_than"]["people who liked the same posts"],
        ),
        ("2. Fresh data over hourly data", fresh["everything fresh"]["more_ndcg_than"]["hourly"]),
        ("Fresh counters alone", fresh["fresh counters"]["more_ndcg_than"]["hourly"]),
    ):
        # A gain of 2.8 standard errors is found in four of five cases.
        smallest = 2.8 * (gain["high"] - gain["low"]) / (2 * 1.96)
        assert re.search(rf"\| {question} \| .* \| {smallest:.1%} \|", TEXT), question


def test_the_texts_name_the_results_of_the_test_day() -> None:
    report = json.loads((ROOT / "results" / "ranker-test.json").read_text())
    text = TEXT[TEXT.index("## What Friday showed") :]
    readme = (ROOT / "README.md").read_text()
    assert f"from commit {report['made_with']['commit'][:7]}" in text
    assert report["result"]["day"] == TEST_DAY.date().isoformat()
    for number, question in enumerate(report["result"]["questions"], start=1):
        gain, answer = question["more_ndcg"], question["answer"].capitalize()
        said = f"{gain['value']:+.0%} ({gain['low']:+.0%} to {gain['high']:+.0%})"
        assert re.search(rf"\| {number}\. .* \| {re.escape(said)} \| \*\*{answer}\*\* \|", text), number
        assert f"| **{answer}** | {said} |" in readme, number
    for name, measured in (_measured("test", "order") | _measured("test", "freshness")).items():
        ndcg, recall = (measured[measure]["value"] for measure in ("ndcg", "recall"))
        assert f"| {name} | {ndcg:.4f} | {recall:.1%} |" in text.lower(), name


def test_the_text_names_what_the_ranker_and_the_towers_learn_from() -> None:
    assert f"The networks learn from {TEACHERS_PERCENT}% of the readers on both learning days" in LINES
    assert f"Takes the first {EACH} posts of each method above" in LINES
    counters = len(COUNTER_NAMES)
    assert f"knows {len(NUMBERS)} numbers about each post: the {counters} counters" in LINES
    assert f"from the right answers among its posts and {OTHERS} others per case" in LINES
    assert f"answers for {LATE_US // 1_000_000} seconds before the case" in LINES
    assert f"is measured for {FRESH_PERCENT}% of the readers" in LINES


def test_the_text_names_the_rule_for_the_two_towers() -> None:
    left = numbers_from([POPULAR, SHARED, AUTHORS])
    assert f"from the posts of the three other methods and {len(left)} numbers" in LINES
    assert f"has less than {WORTH_KEEPING:.0%} less NDCG on Thursday, the towers are left out" in LINES


def test_the_text_names_the_models() -> None:
    regression, boosted, networks = KINDS
    assert [kind.name for kind in KINDS] == ["logistic regression", "boosted trees", "neural network"]
    assert {each.shrinkage for each in regression.settings} == {2, 8}
    assert {len(each.facts) - len(FACTS) for each in regression.settings} == {0, 5}
    assert "With and without five pairs of numbers; shrinkage 2 or 8" in LINES
    assert {(each.leaves, each.rounds) for each in boosted.settings} == {
        (15, 200),
        (15, 400),
        (63, 200),
        (63, 400),
    }
    assert "15 or 63 leaves; 200 or 400 trees" in LINES
    assert [(each.pairs, each.layers) for each in networks.settings] == [(True, ()), (False, (32,))]
    assert "Products of vectors, or a hidden layer of 32" in LINES
