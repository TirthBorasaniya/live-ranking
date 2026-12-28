"""The two towers on a made-up network where it is known why people like posts."""

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest

from live_ranking.learning.measures import ndcg
from live_ranking.ranking import cases, methods, towers
from live_ranking.ranking.compare import compare
from live_ranking.ranking.descriptions import MEDIA, SCALE, Descriptions
from live_ranking.ranking.methods import POPULAR
from live_ranking.ranking.protocol import HISTORY_DAY, LEARNING_DAYS
from live_ranking.ranking.towers import LANGUAGES, FoundByTowers, Settings, Towers, _Offer
from tests.tastes import Tastes

SMALL = Settings(width=16, layer=32, likes=10, rare=5, passes=12, speed=0.01)


@pytest.fixture(scope="module")
def world() -> tuple[duckdb.DuckDBPyConnection, Descriptions, Towers]:
    """Towers that learned on the second of three days, and the cases of the third."""
    con, tastes = duckdb.connect(config={"threads": 1}), Tastes.draw(0.9, days=3, readers=300, likes=9000)
    tastes.fill(con, HISTORY_DAY)
    descriptions = tastes.describe()
    cases.draw(con, LEARNING_DAYS[0], percent=100)
    learned = towers.learn(towers.examples(con, descriptions, SMALL.likes), descriptions, SMALL)
    cases.draw(con, LEARNING_DAYS[1], percent=100)
    return con, descriptions, learned


def test_towers_learn_what_readers_like(world: Any) -> None:
    con, descriptions, learned = world
    methods.rank(con, {"towers": FoundByTowers(learned, descriptions)})
    found = compare(con, [POPULAR, "towers"])
    assert found["choice"] == "towers"
    assert found["steps"][0]["better_by"]["low"] > 0.3
    assert len(learned.authors) > 20


def test_a_reader_without_likes_gets_what_most_people_like(world: Any) -> None:
    learned = world[2]
    assert learned.settings == SMALL
    vectors = learned.readers(
        np.zeros((0, SMALL.width), np.float32), np.zeros(0, np.float32), np.zeros(0, np.int64), 2
    )
    assert np.isfinite(vectors).all()
    assert (vectors[0] == vectors[1]).all()


def test_the_arrays_do_what_the_networks_did(world: Any, tmp_path: Path) -> None:
    _, descriptions, learned = world
    learned.save(tmp_path / "towers.npz")
    learned = Towers.read(tmp_path / "towers.npz")
    random = np.random.default_rng(3)
    row, language = random.integers(0, len(descriptions.post), 50), random.integers(0, len(LANGUAGES) + 1, 50)
    author = np.concatenate([learned.authors[:25], np.arange(25, dtype=np.uint64)])
    numbers, age = random.random((50, 3)).astype(np.float32), random.random(50).astype(np.float32) * 24
    reader = np.sort(random.integers(0, 8, 50))
    sizes = np.array([len(learned.authors) + 1, len(LANGUAGES) + 1, len(MEDIA)])
    np.savez(
        tmp_path / "rows.npz", text=descriptions.text[row].astype(np.float32) / SCALE, language=language,
        author=towers.author_numbers(learned.authors, author), media=descriptions.media[row].astype(np.int64),
        numbers=numbers, age=age, reader=reader, sizes=sizes,
    )  # fmt: skip
    # PyTorch and LightGBM cannot share a process on a Mac, and other tests use LightGBM.
    code = """
import json, sys, numpy as np, torch
from live_ranking.ranking.towers_training import Towers
folder = sys.argv[1]
with np.load(folder + "/towers.npz") as file: arrays = dict(file)
with np.load(folder + "/rows.npz") as file:
    rows = {name: torch.from_numpy(each) for name, each in file.items()}
settings = json.loads(str(arrays.pop("settings"))); arrays.pop("authors")
towers = Towers(rows["sizes"].tolist(), rows["text"].shape[1], 3, settings["width"], settings["layer"])
towers.load_state_dict({name: torch.from_numpy(np.asarray(each)) for name, each in arrays.items()})
with torch.no_grad():
    about = towers.about(rows["text"], rows["author"], rows["language"], rows["media"])
    posts = towers.posts(about, rows["numbers"])
    readers = towers.readers(about, rows["age"], rows["reader"], 9)
np.savez(folder + "/found.npz", about=about.numpy(), posts=posts.numpy(), readers=readers.numpy())
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, capture_output=True)
    about = learned.about(descriptions, row, author, language)
    with np.load(tmp_path / "found.npz") as found:
        np.testing.assert_allclose(about, found["about"], atol=1e-5)
        np.testing.assert_allclose(learned.posts(about, numbers), found["posts"], atol=1e-5)
        np.testing.assert_allclose(learned.readers(about, age, reader, 9), found["readers"], atol=1e-5)


@pytest.mark.parametrize("bits", [0, 1, 6])
@pytest.mark.parametrize("wanted", [5, 400, 3000])
def test_the_quick_search_finds_the_same_as_sorting_everything(
    bits: int, wanted: int, monkeypatch: Any
) -> None:
    monkeypatch.setattr(towers, "_SAMPLE", 200)
    random = np.random.default_rng(bits)
    spoken = np.int64(1) << random.integers(0, 4, 6000)
    # The highest scores belong to a language that is not offered.
    scores = (random.normal(size=6000) + 5 * (spoken == 8)).astype(np.float32)
    allowed = np.flatnonzero(spoken & bits) if bits else np.arange(6000)
    places, found = _Offer.of(spoken, bits).best(scores, wanted)
    expected = np.sort(scores[allowed])[::-1][:wanted]
    np.testing.assert_array_equal(np.sort(found)[::-1], expected)
    np.testing.assert_array_equal(scores[places], found)
    assert np.isin(places, allowed).all()


def test_the_quick_search_notices_a_misleading_sample(monkeypatch: Any) -> None:
    monkeypatch.setattr(towers, "_SAMPLE", 200)
    offer = _Offer.of(np.ones(6000, np.int64), 1)
    scores = np.random.default_rng(1).random(6000).astype(np.float32)
    # Few posts have a high score, but all of them are in the sample.
    scores[offer.sample[:60]] += 10
    _, found = offer.best(scores, 400)
    np.testing.assert_array_equal(np.sort(found)[::-1], np.sort(scores)[::-1][:400])


def test_examples_know_only_what_was_stored(world: Any) -> None:
    """The examples of an hour stay the same if everything after it is missing, except for the answers."""
    con, descriptions, _ = world
    cases.draw(con, LEARNING_DAYS[0], percent=100)
    whole = towers.examples(con, descriptions, 10)
    hours = con.execute("SELECT DISTINCT stored_us FROM cases ORDER BY 1").fetchall()
    ((hour,),) = hours[9:10]
    con.execute("BEGIN")
    con.execute("DELETE FROM likes WHERE since_us >= ?", [hour])
    con.execute("DELETE FROM posts WHERE since_us >= ?", [hour])
    con.execute("DELETE FROM cases WHERE stored_us <> ?", [hour])
    (cut,) = towers.examples(con, descriptions, 10)
    con.execute("ROLLBACK")
    before = whole[9]
    for name in ("liked_row", "liked_age", "likes", "pool"):
        np.testing.assert_array_equal(cut[name], before[name])
    assert before["share"].sum() == pytest.approx(1)
    assert (
        np.bincount(np.repeat(np.arange(len(before["answers"])), before["answers"])) == before["answers"]
    ).all()


def test_a_tower_without_known_authors(world: Any) -> None:
    _, descriptions, learned = world
    assert (towers.author_numbers(np.zeros(0, np.uint64), np.arange(3, dtype=np.uint64)) == 0).all()
    strangers = replace(learned, authors=np.array([5], np.uint64))
    assert strangers.about(
        descriptions, np.arange(2), np.array([5, 6], np.uint64), np.zeros(2, np.int64)
    ).shape == (2, 16)
    assert ndcg(np.array([1]), np.array([0]), np.array([1]), first=3) == 1


def test_examples_can_be_shortened_to_the_last_likes(world: Any) -> None:
    con, descriptions, _ = world
    cases.draw(con, LEARNING_DAYS[0], percent=100)
    long, short = (towers.examples(con, descriptions, likes)[5] for likes in (10, 3))
    assert long["likes"].max() == 10
    shortened = towers.shortened(long, 3)
    for name, expected in short.items():
        np.testing.assert_array_equal(shortened[name], expected, err_msg=name)
