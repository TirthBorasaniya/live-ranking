"""Texts as vectors, with a model of five tokens, and the descriptions of made-up posts."""

import hashlib
import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import numpy as np
import pytest
from numpy.typing import NDArray

from live_ranking.events import Event
from live_ranking.ranking import descriptions, text
from live_ranking.ranking.descriptions import MEDIA, SCALE, Descriptions, describe
from live_ranking.ranking.protocol import DAY, HISTORY_DAY, LEARNING_DAYS, TEST_DAY, Sealed
from live_ranking.ranking.text import ModelProblem, TextModel, fetch
from live_ranking.storage.store import Store
from tests.helpers import number, post
from tests.memory import MemoryStore

WORDS = {"[PAD]": 0, "[UNK]": 1, "cat": 2, "dog": 3, "bird": 4}
VECTORS = np.array([[9, 9], [9, 9], [1, 0], [0, 1], [3, 4]], np.float32)
TOKENIZER: dict[str, Any] = {
    "version": "1.0", "truncation": None, "padding": None, "added_tokens": [], "normalizer": None,
    "pre_tokenizer": {"type": "Whitespace"}, "post_processor": None, "decoder": None,
    "model": {"type": "WordLevel", "vocab": WORDS, "unk_token": "[UNK]"},
}  # fmt: skip


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """The files of a small model, as they would be on the server."""
    header = json.dumps(
        {
            "__metadata__": {"format": "pt"},
            "embeddings": {"dtype": "F32", "shape": [5, 2], "data_offsets": [0, 40]},
        }
    ).encode()
    files = {
        "model.safetensors": len(header).to_bytes(8, "little") + header + VECTORS.tobytes(),
        "tokenizer.json": json.dumps(TOKENIZER).encode(),
    }
    sums = {name: (len(content), hashlib.sha256(content).hexdigest()) for name, content in files.items()}
    monkeypatch.setattr(text, "FILES", sums)
    return files


@pytest.fixture
def asked(published: dict[str, bytes], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answers downloads from memory, and records what was asked for."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, content=published[asked[-1]])

    client = httpx.Client(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(httpx, "stream", client.stream)
    return asked


def test_the_model_is_downloaded_once(asked: list[str], tmp_path: Path) -> None:
    size = fetch(tmp_path)
    assert size == sum(file.stat().st_size for file in tmp_path.iterdir())
    assert sorted(asked) == ["model.safetensors", "tokenizer.json"]
    assert fetch(tmp_path) == size
    assert len(asked) == 2


def test_another_file_than_the_published_one_is_refused(
    asked: list[str], published: dict[str, bytes], tmp_path: Path
) -> None:
    published["tokenizer.json"] = published["tokenizer.json"].replace(b"cat", b"cow")
    with pytest.raises(ModelProblem, match=r"tokenizer\.json differs"):
        fetch(tmp_path)
    assert not (tmp_path / "tokenizer.json").exists()
    with pytest.raises(ModelProblem, match="is missing"):
        TextModel(tmp_path)


def test_a_text_gets_the_average_of_its_words(asked: list[str], tmp_path: Path) -> None:
    fetch(tmp_path)
    model = TextModel(tmp_path)
    found = model.vectors(["cat", "cat dog", "bird", "cat zebra", "zebra", "", "dog " * 300 + "bird"])
    half = np.sqrt(0.5)
    expected = [[1, 0], [half, half], [0.6, 0.8], [1, 0], [0, 0], [0, 0], [0, 1]]
    np.testing.assert_allclose(found, expected, atol=1e-6)
    assert model.vectors([]).shape == (0, 2)


class Lengths:
    """Describes a text by its length, so that the tests can see which text it got."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def vectors(self, texts: Sequence[str]) -> NDArray[np.float32]:
        self.seen += texts
        long = np.array([[min(len(each), 40) / 100, 0.1] for each in texts], np.float32).reshape(-1, 2)
        return long * np.array([bool(each) for each in texts], np.float32)[:, None]


def made_up(day_us: int) -> list[Event]:
    images = {"$type": "app.bsky.embed.images", "images": [{"alt": "a cat"}, {"alt": ""}]}
    return [
        post(1, day_us + 5, "did:a", "one", "hello", langs=["en"]),
        post(2, day_us + 6, "did:a", "two", "look", embed=images),
        post(
            3,
            day_us + 7,
            "did:a",
            "three",
            "yes",
            reply={"parent": {"uri": "at://x"}, "root": {"uri": "at://x"}},
        ),
        post(4, day_us + 8, "did:a", "four", "hidden", labels={"values": [{"val": "porn"}]}),
        post(5, day_us + 9, "did:a", "five", ""),
        post(6, day_us + 7_200_000_000, "did:a", "one", "hello again"),
        post(7, day_us + 7_200_000_001, "did:b", "six", "edited", kind="update"),
    ]


def test_every_post_that_may_be_offered_is_described_once(tmp_path: Path) -> None:
    model = Lengths()
    day_us = int(HISTORY_DAY.timestamp() * 1e6)
    store = cast(Store, MemoryStore(made_up(day_us)))
    assert describe(store, tmp_path, cast(TextModel, model), HISTORY_DAY) == 4
    assert "yes" not in model.seen
    assert "hidden" not in model.seen
    assert "look\na cat" in model.seen
    found = Descriptions.read(tmp_path, [HISTORY_DAY])
    names = {name: number(f"did:{name}") for name in ("a/one", "a/two", "a/five", "b/six")}
    row = dict(zip(names, found.rows(np.array(list(names.values()), np.uint64)).tolist(), strict=True))
    assert -1 not in row.values()
    assert found.rows(np.array([number("did:a/three"), 7], np.uint64)).tolist() == [-1, -1]
    assert MEDIA[found.media[row["a/two"]]] == "images"
    assert MEDIA[found.media[row["a/one"]]] == ""
    assert not found.text[row["a/five"]].any(), "no text, no direction"
    asked = len(model.seen)
    assert describe(store, tmp_path, cast(TextModel, model), HISTORY_DAY) == 4
    assert len(model.seen) == asked, "a day is described once"
    turned = {name: found.text[place].astype(float) / SCALE for name, place in row.items()}
    apart = np.linalg.norm(turned["a/one"] - turned["b/six"])
    assert apart == pytest.approx(0.01, abs=2 / SCALE), "the first text of a post counts, and distances stay"


def test_the_test_day_is_not_described(tmp_path: Path) -> None:
    model = cast(TextModel, Lengths())
    with pytest.raises(Sealed):
        describe(cast(Store, MemoryStore([])), tmp_path, model, TEST_DAY)
    assert not list(tmp_path.iterdir())


def test_later_descriptions_do_not_replace_earlier_ones() -> None:
    def one(posts: list[int], medium: int) -> Descriptions:
        count = len(posts)
        return Descriptions(
            np.array(posts, np.uint64), np.full(count, medium, np.uint8), np.full((count, 2), medium, np.int8)
        )

    found = Descriptions.joined([one([5, 9], 1), one([2, 5], 2)])
    assert found.post.tolist() == [2, 5, 9]
    assert found.media.tolist() == [2, 1, 1]
    assert found.text[:, 0].tolist() == [2, 1, 1]
    assert descriptions.WIDTH == 128
    assert LEARNING_DAYS[0] - HISTORY_DAY == DAY == timedelta(days=1)
