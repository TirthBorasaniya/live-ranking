"""What posts are about: vectors of their text, and whether they come with pictures, a video or a link.

Descriptions are made once for each day and kept in a folder next to the collected data. They come from posts
of users, so they are as private as the posts, and they are deleted with them.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa
from numpy.typing import NDArray

from live_ranking.feed.popular import UNSAFE
from live_ranking.ranking.events import table
from live_ranking.ranking.protocol import DAY, HISTORY_DAY, check_open
from live_ranking.ranking.text import TextModel
from live_ranking.storage.store import HOUR, Store

# The directions in which texts differ most. They keep four fifths of the differences.
WIDTH: Final = 128
# Vectors are stored as whole numbers from -127 to 127. Nearly all of their parts are between -0.5 and 0.5.
SCALE: Final = 254
# What a post may come with. The first one stands for nothing, and for kinds that are not known yet.
MEDIA: Final = ("", "images", "video", "external", "record", "recordWithMedia", "gallery")

_COLUMNS: Final = ("did", "rkey", "text", "link_title", "alts", "embed", "reply_parent", "labels")
_TEXTS: Final = f"""
SELECT md5_number_lower(did || '/' || rkey) AS post,
    coalesce(list_position({list(MEDIA)}, embed) - 1, 0)::UTINYINT AS media,
    trim(concat_ws(chr(10), text, link_title, array_to_string(alts, chr(10))), chr(10)) AS text
FROM stored WHERE reply_parent IS NULL AND NOT list_has_any(labels, {list(UNSAFE)})
"""
_SAMPLE: Final = 50_000


@dataclass(frozen=True, slots=True)
class Descriptions:
    """One row for each post that may be offered, in the order of the numbers of the posts."""

    post: NDArray[np.uint64]
    media: NDArray[np.uint8]
    text: NDArray[np.int8]

    def rows(self, posts: NDArray[np.uint64]) -> NDArray[np.int64]:
        """Return the row of each post, or -1 if it has none."""
        found = np.minimum(np.searchsorted(self.post, posts), len(self.post) - 1)
        return np.where(self.post[found] == posts, found, -1)

    @classmethod
    def read(cls, folder: Path, days: Sequence[datetime]) -> "Descriptions":
        parts = []
        for day in days:
            with np.load(_path(folder, day)) as stored:
                parts.append(cls(stored["post"], stored["media"], stored["text"]))
        return cls.joined(parts)

    @classmethod
    def joined(cls, parts: Sequence["Descriptions"]) -> "Descriptions":
        """Put descriptions into the order of the posts. If a post was sent again, the first one counts."""
        post, first = np.unique(np.concatenate([part.post for part in parts]), return_index=True)
        media = np.concatenate([part.media for part in parts])[first]
        return cls(post, media, np.concatenate([part.text for part in parts])[first])


def describe(store: Store, folder: Path, model: TextModel, day: datetime) -> int:
    """Store the descriptions of a day, if they are not there yet. Returns how many there are.

    The directions of the vectors come from the history day, so that they do not depend on any other.
    """
    check_open(day, day + DAY)
    folder.mkdir(parents=True, exist_ok=True)
    if not _path(folder, day).exists():
        mean, directions = _directions(store, folder, model)
        parts = []
        for hour in (day + HOUR * number for number in range(24)):
            post, media, texts = _texts(store, hour)
            vectors = model.vectors(texts)
            known = np.any(vectors != 0, axis=1, keepdims=True)
            turned = np.where(known, (vectors - mean) @ directions, 0)
            text = np.clip(np.rint(turned * SCALE), -127, 127).astype(np.int8)
            parts.append(Descriptions(post, media, text))
        found = Descriptions.joined(parts)
        _write(_path(folder, day), {"post": found.post, "media": found.media, "text": found.text})
    with np.load(_path(folder, day)) as stored:
        return len(stored["post"])


def _directions(
    store: Store, folder: Path, model: TextModel
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    path = folder / "directions.npz"
    if not path.exists():
        texts = [text for hour in (0, 6, 12, 18) for text in _texts(store, HISTORY_DAY + HOUR * hour)[2]]
        vectors = model.vectors(texts[:: max(1, len(texts) // _SAMPLE)])
        vectors = vectors[np.any(vectors != 0, axis=1)]
        mean = vectors.mean(axis=0)
        _, spread = np.linalg.eigh((vectors - mean).T @ (vectors - mean))
        _write(path, {"mean": mean, "directions": spread[:, ::-1][:, :WIDTH]})
    with np.load(path) as stored:
        return stored["mean"], stored["directions"]


def _texts(store: Store, hour: datetime) -> tuple[NDArray[np.uint64], NDArray[np.uint8], list[str]]:
    with duckdb.connect(config={"threads": 1}) as con:
        stored = [
            store.snapshot(name, hour, hour + HOUR).scan(hour, hour + HOUR, _COLUMNS).read_all()
            for name in ("posts", "post_edits")
        ]
        con.register("stored", pa.concat_tables(stored))
        found = table(con, _TEXTS)
    return found["post"].to_numpy(), found["media"].to_numpy(), found["text"].to_pylist()


def _path(folder: Path, day: datetime) -> Path:
    return folder / f"posts-{day:%Y-%m-%d}.npz"


def _write(path: Path, arrays: dict[str, Any]) -> None:
    partly = path.with_suffix(".part")
    with partly.open("wb") as file:
        np.savez(file, **arrays)
    partly.replace(path)
