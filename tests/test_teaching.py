"""The model of the live ranking: what it learns from, and when it may be used."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import numpy as np
import pyarrow as pa
import pytest

from live_ranking.learning import trees
from live_ranking.learning.facts import Floats
from live_ranking.live import teaching
from live_ranking.live.teaching import NoModel, taught, teach
from live_ranking.ranking import cases, chosen, methods
from live_ranking.ranking.choose import loaded
from live_ranking.ranking.compare import compare
from live_ranking.ranking.protocol import DAY, HISTORY_DAY, SETTINGS_DAY
from live_ranking.ranking.ranker import SHARED
from live_ranking.storage.store import Store
from tests.memory import MemoryStore
from tests.tastes import Tastes

SMALL = trees.Settings((), chosen.RANKER_SETTINGS.numbers, leaves=7, rounds=40)


@pytest.fixture(scope="module")
def made_up() -> Iterator[Store]:
    """Four days up to the settings day, in which readers have tastes. Cases begin in three hours only."""
    tastes = Tastes.draw(0.8, days=4, readers=150, posts=600, likes=5000)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cases, "CASE_HOURS", range(12, 15))
        patch.setattr(chosen, "RANKER_SETTINGS", SMALL)
        patch.setattr(teaching, "FRESH_PERCENT", 100)
        patch.setattr(teaching, "TEACHERS", 200)
        yield cast(Store, MemoryStore(tastes.events(HISTORY_DAY)))


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("ranker")


@pytest.fixture(scope="module")
def about(made_up: Store, folder: Path) -> dict[str, Any]:
    return teach(made_up, folder)


def test_a_model_that_orders_better_is_kept(about: dict[str, Any], folder: Path) -> None:
    assert (about["learned_on"], about["compared_on"]) == ("2026-12-09", "2026-12-10")
    assert about["cases_to_learn_from"] == 200
    assert about["ndcg"]["ranker"]["value"] > about["ndcg"][SHARED]["value"]
    assert about["more_ndcg"]["low"] > 0
    assert about["used"]
    assert json.loads((folder / teaching.FILE).read_text())["about"] == json.loads(json.dumps(about))
    name, model = taught(folder)
    assert len(name) == 8
    known = pa.table({each: np.linspace(0, 9, 50, dtype=np.float32) for each in SMALL.numbers})
    assert len(np.unique(model.predict(known))) > 5


def test_the_simple_order_is_that_of_the_offline_comparison(about: dict[str, Any], made_up: Store) -> None:
    with loaded(made_up, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        assert cases.draw(con, SETTINGS_DAY, percent=100)["cases"] == about["cases"] > 100
        methods.rank(con, {SHARED: chosen.SHARED_LIKES}, known="time_us")
        expected = compare(con, ["popular", SHARED])["readers"]["all"]["methods"][SHARED]["ndcg"]
    assert about["ndcg"][SHARED] == pytest.approx(expected)


class Backwards:
    """Puts the best posts last."""

    def predict(self, table: pa.Table) -> Floats:
        return cast(Floats, np.nan_to_num(table["shared_place"].to_numpy().astype(float), nan=0))


def test_a_model_that_is_not_better_is_not_used(
    made_up: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trees, "fit", lambda *_: Backwards())
    assert not teach(made_up, tmp_path)["used"]
    with pytest.raises(NoModel, match="no model"):
        taught(tmp_path)


def test_a_saved_model_predicts_the_same() -> None:
    random = np.random.default_rng(1)
    table = pa.table({"fact": random.choice(["a", "b", "c"], 5000), "number": random.normal(size=5000)})
    happened = (random.random(5000) < 0.3 + 0.2 * (table["number"].to_numpy() > 0)).astype(float)
    model = trees.fit(table, happened, np.ones(5000), trees.Settings(("fact",), ("number",), 15, 60))
    again = trees.Trees.from_json(model.to_json())
    assert np.array_equal(again.predict(table), model.predict(table))
    assert again.vocabulary == model.vocabulary


def test_rows_to_learn_from_stand_for_all_candidates() -> None:
    posts = np.arange(500, dtype=np.uint64)
    answer = teaching._Answer(1, posts, pa.table({"number": posts}), np.array([3, 400, 999], np.uint64))
    known, happened, weight = teaching._to_learn_from(answer, seed=1)
    assert known["number"].to_numpy()[happened == 1].tolist() == [3, 400]
    assert len(happened) == 32
    assert happened.sum() == 2
    assert weight.sum() == pytest.approx(500)
    assert len(set(known["number"].to_pylist())) == 32
