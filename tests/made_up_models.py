"""Models that learned nothing, but whose answers depend on everything that they are told."""

from collections.abc import Iterable

import numpy as np
import pyarrow as pa

from live_ranking.events import POST, Event
from live_ranking.learning.facts import Floats
from live_ranking.ranking.descriptions import MEDIA, WIDTH, Descriptions
from live_ranking.ranking.ranker import NUMBERS
from live_ranking.ranking.towers import LANGUAGES, Settings, Towers
from tests.helpers import number

SETTINGS = Settings(width=8, layer=16, likes=5)


class AnyOrder:
    """Adds up all numbers with random weights."""

    def predict(self, table: pa.Table) -> Floats:
        weights = np.random.default_rng(1).normal(size=len(NUMBERS))
        total = np.zeros(table.num_rows)
        for name, weight in zip(NUMBERS, weights, strict=True):
            total += weight * np.nan_to_num(np.log1p(np.abs(table[name].to_numpy())), nan=-1)
        return total


def any_descriptions(events: Iterable[Event]) -> Descriptions:
    """Describe each post by its number, in the same way in every run."""
    posts = np.unique(
        np.array([number(f"{e.did}/{e.rkey}") for e in events if e.collection == POST], np.uint64)
    )
    text = np.array([np.random.default_rng(post).integers(-40, 40, WIDTH) for post in posts], np.int8)
    return Descriptions(posts, (posts % len(MEDIA)).astype(np.uint8), text)


def any_towers(authors: Iterable[str]) -> Towers:
    random, width, layer = np.random.default_rng(4), SETTINGS.width, SETTINGS.layer
    known = np.sort(np.array([number(author) for author in authors], np.uint64))
    shapes = {
        "authors.weight": (len(known) + 1, 32), "languages.weight": (len(LANGUAGES) + 1, 8),
        "media.weight": (len(MEDIA), 8), "post.0.weight": (layer, WIDTH + 48), "post.0.bias": (layer,),
        "post.1.weight": (width, layer), "post.1.bias": (width,), "numbers.0.weight": (32, 3),
        "numbers.0.bias": (32,), "numbers.1.weight": (width + 1, 32), "numbers.1.bias": (width + 1,),
        "reader.0.weight": (layer, width + 1), "reader.0.bias": (layer,), "reader.1.weight": (width, layer),
        "reader.1.bias": (width,), "same": (), "fading": (),
    }  # fmt: skip
    arrays = {name: random.normal(size=shape).astype(np.float32) for name, shape in shapes.items()}
    return Towers(SETTINGS, known, arrays)
