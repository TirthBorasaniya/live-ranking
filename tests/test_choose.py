"""How settings are chosen, on made-up days in the place of the real ones."""

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pyarrow as pa
import pytest

from live_ranking.events import Event, HourUnavailable, to_us
from live_ranking.learning import logistic, trees
from live_ranking.learning.facts import Floats
from live_ranking.learning.kinds import Kind
from live_ranking.ranking import cases, choose, chosen, cli, towers
from live_ranking.ranking.choose import one_after_the_other
from live_ranking.ranking.freshness import SIDES
from live_ranking.ranking.methods import CHOICES, Method
from live_ranking.ranking.protocol import DAY, HISTORY_DAY, LEARNING_DAYS, SETTINGS_DAY
from live_ranking.ranking.ranker import FACTS, NUMBERS
from live_ranking.storage.store import Store
from tests.flink import needs_job
from tests.memory import MemoryStore
from tests.tastes import Tastes


@dataclass(frozen=True)
class Settings:
    width: int = 2
    depth: int = 1
    speed: float = 0.5


def test_settings_are_tried_one_after_the_other() -> None:
    asked: list[Settings] = []

    def early(options: Mapping[str, Settings]) -> dict[str, tuple[float, float]]:
        asked.extend(options.values())
        return {name: (each.width * 10 - each.depth, -each.width) for name, each in options.items()}

    best, tried = one_after_the_other(Settings(), {"width": (1, 2, 3), "depth": (1, 0, 2)}, early)
    assert best == Settings(width=3, depth=0)
    assert asked == [Settings(1), Settings(2), Settings(3), Settings(3, 0), Settings(3, 2)], "each only once"
    assert [(each["setting"], each["value"], each["ndcg"], each["chosen"]) for each in tried] == [
        ("width", 1, 9, False), ("width", 2, 19, False), ("width", 3, 29, True),
        ("depth", 1, 29, False), ("depth", 0, 30, True), ("depth", 2, 28, False),
    ]  # fmt: skip


@pytest.fixture(scope="module")
def tastes() -> Tastes:
    return Tastes.draw(0.8, days=4, readers=200, posts=600, likes=5000)


@pytest.fixture(scope="module")
def made_up(tastes: Tastes) -> Iterator[Store]:
    """Four days up to the settings day, in which readers have tastes. Cases begin in three hours only."""

    def load(con: Any, store: Store, start: datetime, end: datetime) -> None:
        tastes.fill(con, HISTORY_DAY)
        for table in ("posts", "likes"):
            con.execute(f"DELETE FROM {table} WHERE since_us NOT BETWEEN ? AND ?", [to_us(start), to_us(end)])

    def draw(con: Any, day: datetime, **_: int) -> dict[str, Any]:
        return cases_draw(con, day, percent=100)

    days = [Event(1, to_us(day), "did:x", "account") for day in (HISTORY_DAY, SETTINGS_DAY + DAY)]
    cases_draw = cases.draw
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(choose, "load", load)
        patch.setattr(cases, "draw", draw)
        patch.setattr(cases, "CASE_HOURS", range(12, 15))
        patch.setitem(choose._DATABASE, "threads", 1)
        yield cast(Store, MemoryStore(days))


@pytest.fixture(scope="module")
def found(made_up: Store) -> dict[str, Any]:
    return choose.shared_likes(made_up)


def test_the_shared_likes_with_the_highest_ndcg_are_chosen(found: dict[str, Any]) -> None:
    tried = found["tried"]
    assert found["comparison"]["choice"] == choose.SHARED
    assert [(each["setting"], each["value"]) for each in tried] == [
        (name, value) for name, values in CHOICES.items() for value in values
    ]
    for name, values in CHOICES.items():
        step = [each for each in tried if each["setting"] == name]
        assert max(step, key=lambda each: each["ndcg"])["chosen"]
        assert sum(each["chosen"] for each in step) == 1
        assert found["chosen"][name] == next(each["value"] for each in step if each["chosen"])
        assert found["chosen"][name] in values
    measured = found["comparison"]["readers"]["all"]["methods"][choose.SHARED]["ndcg"]["value"]
    assert measured == pytest.approx([each["ndcg"] for each in tried if each["chosen"]][-1])


def test_a_longer_memory_knows_more_readers(found: dict[str, Any]) -> None:
    longer = found["longer_memory"]
    shares = list(longer["cases_with_an_earlier_like"].values())
    assert 0 < shares[0] <= shares[1] <= shares[2] <= 1
    measured = longer["comparison"]["readers"]["all"]["methods"]
    assert list(measured) == ["popular", "24 hours", "48 hours", "72 hours"]
    assert measured["24 hours"]["ndcg"] != measured["72 hours"]["ndcg"]


@pytest.fixture(scope="module")
def folder(tastes: Tastes, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The private folder of the ranker, with descriptions of all posts in the file of each day."""
    folder, described = tmp_path_factory.mktemp("ranker"), tastes.describe()
    (folder / choose.DESCRIBED).mkdir()
    for day in (HISTORY_DAY, *LEARNING_DAYS, SETTINGS_DAY):
        path = folder / choose.DESCRIBED / f"posts-{day:%Y-%m-%d}.npz"
        np.savez(path, post=described.post, media=described.media, text=described.text)
    return folder


@pytest.fixture(scope="module")
def taught(made_up: Store, folder: Path) -> Iterator[dict[str, Any]]:
    """Towers with a short list of settings to choose from. The ranker takes the chosen ones."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(towers, "CHOICES", {"rare": (5,), "speed": (0.0001, 0.01), "likes": (10,)})
        found = choose.two_towers(made_up, folder)
        patch.setattr(chosen, "TOWERS", towers.Settings(**found["chosen"]))
        yield found


def test_the_towers_with_the_highest_ndcg_are_kept(taught: dict[str, Any], folder: Path) -> None:
    slow, fast = (each for each in taught["tried"] if each["setting"] == "speed")
    assert fast["ndcg"] > slow["ndcg"]
    assert (fast["chosen"], taught["chosen"]["speed"], taught["comparison"]["choice"]) == (
        True,
        0.01,
        "two towers",
    )
    both, first = (
        towers.Towers.read(folder / name) for name in (choose.LEARNED, choose.LEARNED_ON_THE_FIRST_DAY)
    )
    assert both.settings == first.settings == towers.Settings(rare=5, speed=0.01, likes=10)
    assert taught["authors_with_a_vector"] == len(both.authors) > 0
    assert not np.array_equal(both.arrays["post.0.weight"], first.arrays["post.0.weight"])


def test_towers_with_other_settings_are_refused(
    taught: dict[str, Any], folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert set(choose.sources(folder, choose.LEARNED, [SETTINGS_DAY])) == {"authors", "shared", "towers"}
    monkeypatch.setattr(chosen, "TOWERS", replace(chosen.TOWERS, passes=9))
    with pytest.raises(ValueError, match="learned with other settings than the chosen"):
        choose.sources(folder, choose.LEARNED, [SETTINGS_DAY])


def test_the_ranker_is_compared_with_every_method(
    taught: dict[str, Any], made_up: Store, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kinds = (
        Kind(
            "logistic regression", logistic.fit, tuple(logistic.Settings(FACTS, each) for each in (2, 10_000))
        ),
        Kind("boosted trees", trees.fit, (trees.Settings((), NUMBERS, 7, 40),)),
    )
    monkeypatch.setattr(choose, "KINDS", kinds)
    taken, sources = [], choose.sources

    def recorded(folder: Path, learned: str, days: Sequence[datetime]) -> Mapping[str, Method]:
        taken.append((learned, tuple(days)))
        return sources(folder, learned, days)

    monkeypatch.setattr(choose, "sources", recorded)
    found = choose.second_step(made_up, folder)
    (first, second), thursday = LEARNING_DAYS, (LEARNING_DAYS[1], SETTINGS_DAY)
    # The towers of the first day do not know the likes of the second, from which the ranker learns.
    assert taken == [
        (choose.LEARNED_ON_THE_FIRST_DAY, (first, second)),
        (choose.LEARNED, thursday),
        (choose.LEARNED_ON_THE_FIRST_DAY, thursday),
    ]
    methods = found["comparison"]["readers"]["all"]["methods"]
    assert list(methods) == [
        "popular", "known authors", "people who liked the same posts", "two towers", "logistic regression",
        "boosted trees",
    ]  # fmt: skip
    assert methods["logistic regression"]["ndcg"]["value"] > methods["popular"]["ndcg"]["value"]
    options = found["tried"]["logistic regression"]
    assert [each["chosen"] for each in options] == [
        each["ndcg"] == max(o["ndcg"] for o in options) for each in options
    ]
    assert methods["logistic regression"]["ndcg"]["value"] == pytest.approx(max(o["ndcg"] for o in options))
    shares = found["right_answers_among_the_candidates"]
    assert shares["all"] >= shares["all but towers"] >= shares["shared"] > 0
    assert shares["all"] >= methods["boosted trees"]["recall"]["value"] * 0.9
    assert found["rows_to_learn_from"] > found["right_answers_among_them"] > 100


def test_the_other_ranker_knows_nothing_from_the_towers(
    taught: dict[str, Any], made_up: Store, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    learned = []

    def learn(rows: pa.Table, happened: Floats, weight: Floats, settings: trees.Settings) -> trees.Trees:
        places, scores = (rows[name].to_numpy() for name in ("towers_place", "towers_score"))
        learned.append((settings.numbers, np.isnan(places).all(), np.isnan(scores).all()))
        return trees.fit(rows, happened, weight, settings)

    monkeypatch.setattr(choose, "KINDS", (Kind(chosen.RANKER, learn, ()),))
    monkeypatch.setattr(chosen, "RANKER_SETTINGS", trees.Settings((), NUMBERS, 7, 40))
    found = choose.without_towers(made_up, folder)
    left = tuple(name for name in NUMBERS if not name.startswith("towers"))
    assert learned == [(NUMBERS, False, False), (left, True, True)]
    assert found["numbers"] == {choose.WITH: 22, choose.WITHOUT: 20}
    reached = found["right_answers_among_the_candidates"]
    assert reached[choose.WITH] > reached[choose.WITHOUT] > 0
    both = found["readers"]["all"]["methods"]
    before, after = (both[name]["ndcg"]["value"] for name in (choose.WITH, choose.WITHOUT))
    assert found["loss"]["value"] == pytest.approx(1 - after / before)
    assert found["loss"]["low"] <= found["loss"]["value"] <= found["loss"]["high"]
    assert found["left_out"] == (after > 0.98 * before)


@needs_job
def test_fresh_counters_are_compared_with_hourly_ones(
    taught: dict[str, Any], made_up: Store, folder: Path
) -> None:
    found = choose.freshness(made_up, folder)
    assert list(found["comparison"]["readers"]["all"]["methods"]) == list(SIDES)
    assert found["events_too_late_for_the_job"] == 0
    assert found["values_of_the_job_compared_with_sql"] > 100
    assert found["ranker"]["kind"] == chosen.RANKER


def test_hours_must_be_there(made_up: Store) -> None:
    with (
        pytest.raises(HourUnavailable, match="24 hours from"),
        choose.loaded(made_up, HISTORY_DAY - DAY, HISTORY_DAY),
    ):
        pass


def test_the_command_writes_what_it_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(cli.DATA_VARIABLE, raising=False)
    monkeypatch.setattr(choose, "shared_likes", lambda store: {"chosen": asdict(Settings())})
    assert cli.main(["--data-dir", str(tmp_path / "data"), "shared-likes"]) == 0
    assert json.loads(capsys.readouterr().out)["chosen"]["width"] == 2
    monkeypatch.undo()
    monkeypatch.delenv(cli.DATA_VARIABLE, raising=False)
    assert cli.main(["--data-dir", str(tmp_path / "data"), "shared-likes"]) == 1
    assert "have not been collected" in capsys.readouterr().err
    assert cli.main(["shared-likes"]) == 1, "no folder was named"
