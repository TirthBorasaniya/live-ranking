"""Answers the feed function: the posts for one reader, best first, each of them checked by Bluesky just now.

It says nothing but a reason if there is no list for the reader, or if it could not be trusted.
"""

import logging
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Any, Final

import numpy as np
import orjson
import pyarrow as pa

from live_ranking.events import POST, from_us
from live_ranking.feed.check import BATCH, CheckFailed, PostCheck
from live_ranking.feed.lists import Entry, few_per_author
from live_ranking.feed.personal import LENGTH, RANK
from live_ranking.live.arrays import U64
from live_ranking.live.following import OLDEST_US, SECOND_US
from live_ranking.live.memory import largest_memory
from live_ranking.live.ranker import LiveRanker
from live_ranking.ranking.events import number
from live_ranking.serving.web import Request, Response

log = logging.getLogger(__name__)

STATUS: Final = "/status"
# How long Bluesky may take for the slowest question about the posts of a list, and when half of the answers
# are enough. Most take 0.2 seconds, but at some times of the day one in twenty takes more than 0.7.
CHECK_S: Final = 0.9
ENOUGH_AFTER_S: Final = 0.5
_PREFIX: Final = "at://"


class NotNow(Exception):
    """There is no list for this reader now. ``status`` says whether that is a fault."""

    def __init__(self, reason: str, status: int = 503) -> None:
        super().__init__(reason)
        self.status = status


class RankingService:
    """Ranks from a state that another thread keeps up to date. Requests may come at the same time."""

    def __init__(
        self, ranker: LiveRanker, algorithm: str, check: PostCheck, *, now: Callable[[], float] = time.time
    ) -> None:
        self._ranker, self._state = ranker, ranker.state
        self._algorithm, self._check, self._now = algorithm, check, now

    def handle(self, request: Request) -> Response:
        if (request.method, request.path) == ("POST", RANK):
            return self._rank(request.body)
        if (request.method, request.path) == ("GET", STATUS):
            return self._status()
        return Response(404)

    def _rank(self, body: bytes) -> Response:
        try:
            asked = orjson.loads(body)
            reader, count = number(asked["reader"]), min(max(int(asked["count"]), 1), LENGTH)
            seen, popular = _posts(asked["seen"]), asked.get("popular") or []
            popular_posts = _posts(popular)
        except (ValueError, KeyError, TypeError, AttributeError):
            return Response(400)
        began = time.perf_counter()
        try:
            found = self._found(reader, seen, popular_posts, count)
        except NotNow as error:
            log.info("no list", extra={"reason": str(error)})
            return _json(error.status, {"reason": str(error)})
        ranked_s = time.perf_counter() - began
        try:
            passed = self._check.passed(entry.uri for entry in found.entries)
        except CheckFailed as error:
            log.error("posts not checked", extra={"reason": str(error)})
            return _json(503, {"reason": "not checked"})
        some = [place for place, entry in enumerate(found.entries) if entry.uri in passed][:count]
        log.info(
            "list made",
            extra={
                "posts": len(some),
                "seconds_behind": self._behind_us(found.now_us) / SECOND_US,
                "ranked_ms": round(1000 * ranked_s),
                "checked_ms": round(1000 * (time.perf_counter() - began - ranked_s)),
            },
        )
        known = found.known.take(pa.array(some, pa.int64()))
        values = np.column_stack([column.to_numpy() for column in known.columns])
        return _json(
            200,
            {
                "as_of": from_us(found.now_us).isoformat(),
                "algorithm": self._algorithm,
                "likes": found.likes,
                "posts": [(found.entries[place].uri, round(found.entries[place].score, 3)) for place in some],
                "numbers": {"names": known.column_names, "values": values},
                "popular": [uri for uri, fits in zip(popular, found.popular, strict=True) if fits],
            },
        )

    def _found(self, reader: int, seen: U64, popular: U64, count: int) -> "_Found":
        """Return what is asked about at Bluesky, and which of the popular posts fit the reader, too."""
        with self._state.lock:
            now_us = self._state.known_us
            if self._behind_us(now_us) > OLDEST_US:
                raise NotNow("behind")
            if not (likes := self._ranker.likes(reader, now_us)):
                raise NotNow("no likes", 200)
            answer = self._ranker.rank(reader, now_us, now_us)
            new = np.flatnonzero(~np.isin(answer.posts, seen))
            names = self._state.posts.names(answer.posts[new])
            fits = self._ranker.fits(reader, popular, now_us) & ~np.isin(popular, seen)
        scores = answer.scores[new].tolist()
        every = {
            address(name): (row, score) for name, row, score in zip(names, new.tolist(), scores, strict=True)
        }
        few = few_per_author(Entry(uri, score, ()) for uri, (_, score) in every.items())
        entries = list(islice(few, max(count, BATCH)))
        rows = pa.array([every[entry.uri][0] for entry in entries], pa.int64())
        return _Found(now_us, likes, entries, answer.known.take(rows), fits.tolist())

    def popular(self, reader: str, languages: Collection[str], count: int) -> list[str]:
        """Return the first popular posts in some languages that fit a reader, or none if Bluesky is late."""
        state = self._state
        with state.lock:
            posts = self._ranker.popular(number(reader), languages, state.known_us)
            names = state.posts.names(posts)
        few = few_per_author(Entry(address(name), 0, ()) for name in names)
        first = [entry.uri for entry in islice(few, count + BATCH)]
        try:
            passed = self._check.passed(first)
        except CheckFailed:
            return []
        return [uri for uri in first if uri in passed][:count]

    def _behind_us(self, known_us: int) -> int:
        return round(self._now() * SECOND_US) - known_us

    def _status(self) -> Response:
        state = self._state
        with state.lock:
            known_us, parts = state.known_us, (state.likes.parts, state.reposts.parts, state.posts.parts)
            likes, reposts, posts = (sum(map(len, each)) for each in parts)
            hours = len({part.begin_us for part in state.likes.parts})
        about = {
            "as_of": from_us(known_us).isoformat(),
            "seconds_behind": self._behind_us(known_us) / SECOND_US,
            "in_memory": {"hours": hours, "likes": likes, "reposts": reposts, "posts": posts},
            "largest_memory_bytes": largest_memory(),
            "algorithm": self._algorithm,
        }
        return _json(200, about)


@dataclass(frozen=True, slots=True)
class _Found:
    """The first posts for a reader at a moment, and what the model knew about each."""

    now_us: int
    likes: int
    entries: Sequence[Entry]
    known: pa.Table
    popular: Sequence[bool]


def address(name: str) -> str:
    """Return the address of a post with a name, which is "account/key"."""
    return f"{_PREFIX}{name.replace('/', f'/{POST}/')}"


def _posts(uris: Sequence[str]) -> U64:
    """Return the numbers of posts that are named by their addresses."""
    names = (uri.removeprefix(_PREFIX).replace(f"/{POST}/", "/") for uri in uris)
    return np.array([number(name) for name in names], np.uint64)


def _json(status: int, data: Any) -> Response:
    body = orjson.dumps(data, option=orjson.OPT_SERIALIZE_NUMPY)
    return Response(status, body, {"content-type": "application/json"})
