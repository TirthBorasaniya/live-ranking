"""Two towers: one network turns a post into a vector, the other a reader. Their product says how they fit.

A post is described by its text, author, language and media, and by its age and its likes at the end of the
last stored hour. The networks do not know its number, so they can place a new post as well. A reader is
described by the posts that the reader liked last.

The networks learn to tell the post that a reader liked from other posts of the same hour. Some of these are
drawn from what others liked, so popular posts come up more often. This is corrected for. PyTorch runs in a
process of its own, as for ``learning.network``. Finding posts needs nothing but numpy.
"""

import json
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
from numpy.typing import NDArray

from live_ranking.ranking.descriptions import MEDIA, SCALE, Descriptions
from live_ranking.ranking.events import run, table
from live_ranking.ranking.methods import LENGTH, prepare_hour
from live_ranking.ranking.protocol import LOOK_BACK_US

type Floats = NDArray[np.float32]
type Rows = NDArray[np.int64]
type Numbers = NDArray[np.uint64]
type Arrays = dict[str, Any]

# Languages by the numbers under which the networks know them. All others share the next number.
LANGUAGES: Final = (
    "", "en", "ja", "pt", "es", "de", "fr", "ko", "nl", "tr", "zh", "it", "ru", "uk", "pl", "th", "sv", "fi",
    "id", "ar", "ne", "hi", "da", "no", "cs", "ca", "el", "he", "vi", "ro",
)  # fmt: skip
# Other posts of an hour to learn from, next to those that somebody liked.
_OTHERS: Final = 60_000
# Posts in reserve, because a case may not offer all of them.
_SPARE: Final = 500
_THREADS: Final = 4
_READERS_AT_ONCE: Final = 64
# Finding the best of a million posts begins with the best of this many, which show how high the scores go.
_SAMPLE: Final = 20_000

_POOL: Final = """
SELECT p.post, p.author, p.languages, ({hour} - p.since_us) / 3.6e9 AS age,
    coalesce(f.likes, 0) AS likes, coalesce(f.trend, 0) AS trend
FROM _offered p LEFT JOIN _fame f USING (post) WHERE p.since_us < {hour} AND p.until_us >= {hour}
ORDER BY p.post
"""
_LAST_LIKES: Final = f"""
SELECT c.id AS case_id, p.place, ({{hour}} - l.since_us) / 3.6e9 AS age
FROM {{cases}} c JOIN likes l USING (reader) JOIN _pool p USING (post)
WHERE c.stored_us = {{hour}} AND l.since_us < {{hour}} AND l.until_us >= {{hour}}
  AND l.since_us >= {{hour}} - {LOOK_BACK_US}
QUALIFY row_number() OVER (PARTITION BY c.id ORDER BY l.since_us DESC, l.post) <= {{likes}}
ORDER BY c.id, l.since_us DESC, l.post
"""
_ANSWERS: Final = """
SELECT c.id AS case_id, p.place FROM cases c JOIN answers a ON a.case_id = c.id JOIN _pool p USING (post)
WHERE c.stored_us = {hour} ORDER BY c.id, p.place
"""


@dataclass(frozen=True, slots=True)
class Settings:
    """``width`` is the length of the vectors, and ``layer`` the size of the hidden layers.

    A reader is described by up to ``likes`` likes. Authors get a vector of their own if they have at least
    ``rare`` of the likes to learn from. It is left out for this share of the posts, ``without_author``, so
    that the networks also learn to do without it. They see every case ``passes`` times.
    """

    width: int = 64
    layer: int = 128
    likes: int = 30
    rare: int = 20
    without_author: float = 0.1
    passes: int = 8
    speed: float = 0.01


# The values to choose from. They are tried one setting after the other, beginning with the defaults above.
CHOICES: Final[Mapping[str, tuple[float, ...]]] = {
    "speed": (0.005, 0.01),
    "passes": (4, 8, 16),
    "width": (64, 128),
    "likes": (10, 30, 100),
}


@dataclass(frozen=True, slots=True)
class Pool:
    """The posts that were known at the end of an hour, in order. Their places are the numbers of the rows."""

    post: Numbers
    author: Numbers
    language: Rows
    spoken: NDArray[np.int64]
    row: Rows
    numbers: Floats

    @classmethod
    def read(cls, con: duckdb.DuckDBPyConnection, hour: int, descriptions: Descriptions) -> "Pool":
        """Find them in the tables of ``prepare_hour``. Creates ``_pool`` with the post and its place."""
        found = table(con, _POOL.format(hour=hour))
        row = descriptions.rows(found["post"].to_numpy())
        found, row = found.filter(pa.array(row >= 0)), row[row >= 0]
        post = found["post"].to_numpy()
        con.register("_places", pa.table({"post": post, "place": np.arange(len(post))}))
        run(con, "CREATE OR REPLACE TEMP TABLE _pool AS FROM _places")
        con.unregister("_places")
        first, spoken = _spoken(found["languages"])
        age, likes, trend = (found[name].to_numpy() for name in ("age", "likes", "trend"))
        numbers = np.column_stack([np.log2(1 + age), np.log1p(likes), np.log1p(trend)]).astype(np.float32)
        return cls(post, found["author"].to_numpy(), first, spoken, row, numbers)


def _spoken(languages: pa.ChunkedArray) -> tuple[Rows, NDArray[np.int64]]:
    """Return the number of the first language of each list, and one bit for each language in it."""
    lists = languages.combine_chunks()
    numbers = pc.fill_null(pc.index_in(lists.flatten(), pa.array(LANGUAGES)), len(LANGUAGES)).to_numpy()
    starts = lists.offsets.to_numpy()[:-1] - lists.offsets[0].as_py()
    length = pc.list_value_length(lists).to_numpy()
    first, bits = np.zeros(len(lists), np.int64), np.zeros(len(lists), np.int64)
    some = length > 0
    first[some] = numbers[starts[some]]
    if some.any():
        bits[some] = np.bitwise_or.reduceat(np.int64(1) << numbers.astype(np.int64), starts[some])
    return first, bits


def examples(con: duckdb.DuckDBPyConnection, descriptions: Descriptions, likes: int) -> list[Arrays]:
    """Return what there is to learn from the cases of a day, for one hour after the other.

    An hour has some posts: all right answers of its cases, and others from its pool. ``answer`` has the
    places of the right answers among them, for one case after the other, and ``answers`` how many each case
    has. The last likes of the readers are told in the same way.
    """
    hours = con.execute("SELECT DISTINCT stored_us FROM cases ORDER BY stored_us").fetchall()
    random, found = np.random.default_rng(1), []
    for (hour,) in hours:
        prepare_hour(con, hour)
        pool = Pool.read(con, hour, descriptions)
        answers = con.execute(_ANSWERS.format(hour=hour)).fetchnumpy()
        cases, case, count = np.unique(answers["case_id"], return_inverse=True, return_counts=True)
        others = random.choice(len(pool.post), min(_OTHERS, len(pool.post)), replace=False)
        posts, place = np.unique(np.concatenate([answers["place"], others]), return_inverse=True)
        answer = place[: len(case)]
        liked = con.execute(_LAST_LIKES.format(hour=hour, cases="cases", likes=likes)).fetchnumpy()
        kept = np.isin(liked["case_id"], cases)
        found.append(
            {
                "row": pool.row[posts],
                "author": pool.author[posts],
                "language": pool.language[posts],
                "numbers": pool.numbers[posts],
                # How often a post comes up if every case shows one of its right answers.
                "share": np.bincount(answer, (1 / count)[case], len(posts)) / len(cases),
                "pool": np.array([len(pool.post)]),
                "answer": answer,
                "answers": count,
                "liked_row": pool.row[liked["place"][kept]],
                "liked_author": pool.author[liked["place"][kept]],
                "liked_language": pool.language[liked["place"][kept]],
                "liked_age": liked["age"][kept].astype(np.float32),
                "likes": np.bincount(np.searchsorted(cases, liked["case_id"][kept]), minlength=len(cases)),
            }
        )
    return found


@dataclass(frozen=True, slots=True)
class Towers:
    """The networks as arrays, and the authors with a vector of their own in the order of their numbers."""

    settings: Settings
    authors: Numbers
    arrays: Arrays

    def save(self, path: Path) -> None:
        with path.with_suffix(".part").open("wb") as file:
            np.savez(file, settings=json.dumps(asdict(self.settings)), authors=self.authors, **self.arrays)
        path.with_suffix(".part").replace(path)

    @classmethod
    def read(cls, path: Path) -> "Towers":
        with np.load(path) as stored:
            arrays = dict(stored)
        return cls(Settings(**json.loads(str(arrays.pop("settings")))), arrays.pop("authors"), arrays)

    def about(self, descriptions: Descriptions, row: Rows, author: Numbers, language: Rows) -> Floats:
        """Return the part of the vector of each post that does not change with time."""
        known, parts = self.arrays, []
        for start in range(0, len(row), 100_000):
            some = slice(start, start + 100_000)
            described = np.column_stack(
                [
                    descriptions.text[row[some]].astype(np.float32) / SCALE,
                    known["authors.weight"][author_numbers(self.authors, author[some])],
                    known["languages.weight"][language[some]],
                    known["media.weight"][descriptions.media[row[some]]],
                ]
            )
            parts.append(_through(known, "post", described.astype(np.float32)))
        return np.concatenate(parts) if parts else np.empty((0, self.settings.width), np.float32)

    def posts(self, about: Floats, numbers: Floats) -> Floats:
        """Return the vectors of posts, with what every reader gives a post in the last column."""
        moving = _through(self.arrays, "numbers", numbers)
        moving[:, :-1] += about
        return moving

    def readers(self, about: Floats, age: Floats, reader: Rows, count: int) -> Floats:
        """Return the vectors of readers, from the posts that they liked and the hours since then."""
        weight = np.exp(-np.exp(self.arrays["fading"]) * age)
        total = np.bincount(reader, weight, count)
        mean = np.column_stack([np.bincount(reader, weight * part, count) for part in about.T])
        mean = (mean / np.maximum(total, 1e-6)[:, None]).astype(np.float32)
        likes = np.log1p(np.bincount(reader, minlength=count))
        known = np.column_stack([mean, likes]).astype(np.float32)
        vectors = mean * self.arrays["same"] + _through(self.arrays, "reader", known)
        return np.column_stack([vectors, np.ones(count, np.float32)]).astype(np.float32)


def author_numbers(known: Numbers, authors: Numbers) -> Rows:
    """Return the number of each author among the known ones, counted from 1, and 0 for all others."""
    if not len(known):
        return np.zeros(len(authors), np.int64)
    place = np.minimum(np.searchsorted(known, authors), len(known) - 1)
    return np.where(known[place] == authors, place + 1, 0)


def _through(arrays: Arrays, name: str, signal: Floats) -> Floats:
    """Send rows through a hidden layer and out, as the network with that name does."""
    hidden = np.maximum(signal @ arrays[f"{name}.0.weight"].T + arrays[f"{name}.0.bias"], 0)
    out: Floats = hidden @ arrays[f"{name}.1.weight"].T + arrays[f"{name}.1.bias"]
    return out


def shortened(hour: Arrays, likes: int) -> Arrays:
    """Leave out all but the last likes of each reader in the examples of an hour."""
    count = hour["likes"]
    place = np.arange(len(hour["liked_row"])) - np.repeat(np.cumsum(count) - count, count)
    kept = place < likes
    fewer = {name: hour[name][kept] for name in ("liked_row", "liked_author", "liked_language", "liked_age")}
    return hour | fewer | {"likes": np.minimum(count, likes)}


def learn(hours: Sequence[Arrays], descriptions: Descriptions, settings: Settings) -> Towers:
    """Teach both networks with the examples of some hours. These need as many likes as the settings name."""
    hours = [shortened(hour, settings.likes) for hour in hours]

    def joined(*names: str) -> NDArray[Any]:
        return np.concatenate([hour[name] for name in names for hour in hours])

    seen, count = np.unique(
        np.concatenate([hour["author"][hour["answer"]] for hour in hours]), return_counts=True
    )
    authors = seen[count >= settings.rare]
    # Every post is described once, although it comes up in many hours.
    used, place = np.unique(joined("row", "liked_row"), return_inverse=True)
    author, language = np.zeros(len(used), np.int64), np.zeros(len(used), np.int64)
    author[place] = author_numbers(authors, joined("author", "liked_author"))
    language[place] = joined("language", "liked_language")
    offered = len(joined("row"))
    names = ("numbers", "share", "pool", "answer", "answers", "liked_age", "likes")
    rows: Arrays = {name: joined(name) for name in names} | {
        "text": descriptions.text[used],
        "media": descriptions.media[used],
        "author": author,
        "language": language,
        "post": place[:offered],
        "liked_post": place[offered:],
        "posts_of_hour": np.array([len(hour["row"]) for hour in hours]),
        "cases_of_hour": np.array([len(hour["answers"]) for hour in hours]),
        "sizes": np.array([len(authors) + 1, len(LANGUAGES) + 1, len(MEDIA)]),
        "scale": np.array(SCALE),
    }
    with tempfile.TemporaryDirectory() as folder:
        np.savez(Path(folder) / "rows.npz", **rows)
        (Path(folder) / "settings.json").write_text(json.dumps(asdict(settings)))
        program = [sys.executable, "-m", "live_ranking.ranking.towers_training", folder]
        done = subprocess.run(program, capture_output=True, text=True)  # noqa: S603
        if done.returncode:
            raise RuntimeError(f"the towers did not learn: {done.stderr[-2000:]}")
        with np.load(Path(folder) / "towers.npz") as arrays:
            return Towers(settings, authors, dict(arrays))


@dataclass(slots=True)
class FoundByTowers:
    """The method for ``methods.rank``. It knows what an hourly job had stored."""

    towers: Towers
    descriptions: Descriptions
    _pool: Pool = field(init=False)
    _posts: Floats = field(init=False)
    _hour: int = field(init=False)
    _cases: Rows = field(init=False)
    _readers: Floats = field(init=False)

    def prepare(self, con: duckdb.DuckDBPyConnection, hour: int) -> None:
        self._hour, self._pool = hour, Pool.read(con, hour, self.descriptions)
        self._posts = self.towers.posts(self._about(slice(None)), self._pool.numbers)

    def find(self, con: duckdb.DuckDBPyConnection) -> str:
        cases = table(con, "SELECT id, languages FROM _batch ORDER BY id")
        self._cases = cases["id"].to_numpy()
        self._readers = self._vectors(con)
        places, scores = self._best(_spoken(cases["languages"])[1])
        found = {
            "case_id": np.repeat(self._cases, [len(each) for each in places]),
            "post": self._pool.post[np.concatenate(places)],
            "score": np.concatenate(scores).astype(np.float64),
        }
        con.register("_by_towers", pa.table(found))
        return "SELECT case_id, post, score FROM _by_towers"

    def scores(self, cases: Rows, posts: Numbers) -> Floats:
        """Return the score of each pair of a case of the last ``find`` and a post, NaN for unknown posts."""
        place = np.minimum(np.searchsorted(self._pool.post, posts), len(self._pool.post) - 1)
        found = np.full(len(posts), np.nan, np.float32)
        known = np.flatnonzero(self._pool.post[place] == posts)
        readers = np.searchsorted(self._cases, cases)
        for part in np.array_split(known, len(known) // 500_000 + 1):
            found[part] = (self._readers[readers[part]] * self._posts[place[part]]).sum(axis=1)
        return found

    def _vectors(self, con: duckdb.DuckDBPyConnection) -> Floats:
        """Return the vectors of the readers of the cases in ``_batch``."""
        wanted = _LAST_LIKES.format(hour=self._hour, cases="_batch", likes=self.towers.settings.likes)
        liked = con.execute(wanted).fetchnumpy()
        about, age = self._about(liked["place"]), liked["age"].astype(np.float32)
        reader = np.searchsorted(self._cases, liked["case_id"])
        return self.towers.readers(about, age, reader, len(self._cases))

    def _about(self, places: Rows | slice) -> Floats:
        pool = self._pool
        return self.towers.about(
            self.descriptions, pool.row[places], pool.author[places], pool.language[places]
        )

    def _best(self, spoken: NDArray[np.int64]) -> tuple[list[Rows], list[Floats]]:
        """Return the places and the scores of the best posts for each reader, in any order."""
        offers = {bits: _Offer.of(self._pool.spoken, bits) for bits in np.unique(spoken).tolist()}

        def block(start: int) -> list[tuple[Rows, Floats]]:
            some = slice(start, start + _READERS_AT_ONCE)
            scores = self._readers[some] @ self._posts.T
            return [
                offers[bits].best(row, LENGTH + _SPARE)
                for row, bits in zip(scores, spoken[some].tolist(), strict=True)
            ]

        with ThreadPoolExecutor(_THREADS) as pool:
            found = [
                each for part in pool.map(block, range(0, len(spoken), _READERS_AT_ONCE)) for each in part
            ]
        return [place for place, _ in found], [score for _, score in found]


@dataclass(frozen=True, slots=True)
class _Offer:
    """The posts in some languages, and a sample of them."""

    allowed: NDArray[np.bool_]
    count: int
    sample: Rows

    @classmethod
    def of(cls, spoken: NDArray[np.int64], bits: int) -> "_Offer":
        allowed = (spoken & bits) != 0 if bits else np.ones(len(spoken), np.bool_)
        places = np.flatnonzero(allowed)
        return cls(allowed, len(places), places[:: max(1, len(places) // _SAMPLE)])

    def best(self, scores: Floats, wanted: int) -> tuple[Rows, Floats]:
        """Return the places and the values of the highest scores, in any order.

        Sorting all scores takes long. The sample says from which score on there are about three times as many
        as needed. If this turns out to be too few, all of them are looked at.
        """
        some, places = scores[self.sample], np.empty(0, np.int64)
        rank = 3 * wanted * len(some) // max(self.count, 1) + 10
        if rank < len(some):
            places = np.flatnonzero(scores >= np.partition(some, -rank)[-rank])
            places = places[self.allowed[places]]
        if len(places) < min(wanted, self.count):
            places = np.flatnonzero(self.allowed)
        if len(places) > wanted:
            places = places[np.argpartition(scores[places], -wanted)[-wanted:]]
        return places, scores[places]
