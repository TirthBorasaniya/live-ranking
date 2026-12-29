"""The live ranking against the SQL that it has to equal."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from live_ranking.learning.facts import Floats
from live_ranking.live import check, parts
from live_ranking.live.check import Differences, by_sql
from live_ranking.live.memory import largest_memory
from live_ranking.live.ranker import LiveRanker
from live_ranking.live.replay import Stream, replay
from live_ranking.live.state import State
from live_ranking.ranking import cases
from live_ranking.ranking.freshness import LATE_US
from live_ranking.ranking.methods import POPULAR, KnownAuthors, Method, SharedLikes
from live_ranking.ranking.ranker import AUTHORS, SHARED, numbers_from
from live_ranking.storage.store import Store
from tests.made_up_days import FIRST_DAY, made_up_days, with_reposts
from tests.memory import MemoryStore
from tests.test_cases import CASE_DAY, DAY, load

NUMBERS = numbers_from([POPULAR, SHARED, AUTHORS])


class SomeOrder:
    """Adds up what is known with random weights."""

    def predict(self, table: pa.Table) -> Floats:
        weights = np.random.default_rng(1).normal(size=len(NUMBERS))
        known = [np.nan_to_num(np.log1p(table[name].to_numpy().astype(float)), nan=-1) for name in NUMBERS]
        return np.asarray(np.column_stack(known) @ weights)


SETTINGS = {
    "chosen": (SharedLikes(likes=200, rare=0.5, busy=0.5, people=1000, half_life_h=1), KnownAuthors(), 200),
    "small": (
        SharedLikes(likes=3, likers=3, people=2, rare=0.5, busy=1.0, half_life_h=3),
        KnownAuthors(loyal=0.7, fame=0.4, half_life_h=5),
        4,
    ),
}


def differences(seed: int, name: str) -> Differences:
    shared, authors, each = SETTINGS[name]
    events, model = with_reposts(made_up_days(seed)), SomeOrder()
    sources: Mapping[str, Method] = {SHARED: shared, AUTHORS: authors}
    con = load(events)
    cases.draw(con, CASE_DAY, percent=100)
    expected = by_sql(con, sources, each=each)
    asked = con.execute("SELECT id, reader, time_us FROM cases ORDER BY id").fetchall()
    state, found = State(hours=72), Differences()
    ranker = LiveRanker(state, model, shared=shared, authors=authors, each=each)
    store = cast(Store, MemoryStore(events))
    stream = Stream(state, replay(store, FIRST_DAY, CASE_DAY + DAY))
    for case, reader, time_us in asked:
        stream.until(time_us)
        posts, known = ranker.find(reader, time_us, time_us - LATE_US)
        found.add(expected.filter(pc.equal(expected["case_id"], case)), posts, known, model)
    return found


@pytest.mark.parametrize("name", SETTINGS)
@pytest.mark.parametrize("seed", range(4))
def test_live_answers_are_those_of_the_sql(seed: int, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parts, "SMALL", 20)
    found = differences(seed, name)
    assert found.answers > 50
    assert found.numbers > 1000
    assert (found.other_posts, found.other_numbers, found.other_places) == (0, 0, 0)


def test_the_commands_compare_and_measure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "SETTINGS_DAY", CASE_DAY)
    monkeypatch.setattr(check, "FRESH_PERCENT", 100)
    store = cast(Store, MemoryStore(with_reposts(made_up_days(2, events=2000))))
    compared = check.compare(store)
    assert compared["answers"] > 40
    assert (compared["other_posts"], compared["other_numbers"], compared["other_places"]) == (0, 0, 0)
    measured = check.measure(store)
    assert measured["in_memory"]["likes"] > 300
    assert measured["ranking"]["answers"] > 5
    assert measured["minutes_caught_up"] == 55


def test_an_order_needs_a_model() -> None:
    with pytest.raises(ValueError, match="without a model"):
        LiveRanker(State()).rank(1, 0, 0)


def test_memory_is_measured_in_bytes() -> None:
    block = np.ones(20_000_000)
    assert block.nbytes < largest_memory() < 100e9


def test_the_readme_says_what_was_measured() -> None:
    results = Path(__file__).resolve().parents[1] / "results"
    compared, measured = (
        json.loads((results / f"ranker-{name}.json").read_text())["result"] for name in ("live", "live-speed")
    )
    assert (compared["other_posts"], compared["other_numbers"], compared["other_places"]) == (0, 0, 0)
    assert compared["answers"] == check.MOMENTS
    readme = " ".join((results.parent / "README.md").read_text().split())
    assert f"At {compared['answers']:,} moments spread over one stored day" in readme
    assert f"the same {compared['numbers'] / 1e6:.1f} million numbers" in readme
    assert (
        f"| Memory of the process, at its highest | {measured['largest_memory_bytes'] / 1e9:.1f} GB |"
        in readme
    )
    assert f"| Time for an answer | {measured['ranking']['median_ms']:.0f} ms for half" in readme
