"""Answers the feed function: the posts for one reader, best first, each of them checked by Bluesky just now.

It says nothing but a reason if there is no list for the reader, or if it could not be trusted.
"""

import logging
import time
from collections.abc import Callable, Sequence
from itertools import islice
from typing import Any, Final

import numpy as np
import orjson

from live_ranking.events import POST, from_us
from live_ranking.feed.check import BATCH, CheckFailed, PostCheck
from live_ranking.feed.lists import Entry, few_per_author
from live_ranking.feed.personal import LENGTH, RANK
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
            seen = [number(uri.removeprefix(_PREFIX).replace(f"/{POST}/", "/")) for uri in asked["seen"]]
        except (ValueError, KeyError, TypeError, AttributeError):
            return Response(400)
        began = time.perf_counter()
        try:
            now_us, found = self._found(reader, np.array(seen, np.uint64), count)
        except NotNow as error:
            log.info("no list", extra={"reason": str(error)})
            return _json(error.status, {"reason": str(error)})
        ranked_s = time.perf_counter() - began
        try:
            passed = self._check.passed(entry.uri for entry in found)
        except CheckFailed as error:
            log.error("posts not checked", extra={"reason": str(error)})
            return _json(503, {"reason": "not checked"})
        posts = [[entry.uri, round(entry.score, 3)] for entry in found if entry.uri in passed][:count]
        log.info(
            "list made",
            extra={
                "posts": len(posts),
                "seconds_behind": self._behind_us(now_us) / SECOND_US,
                "ranked_ms": round(1000 * ranked_s),
                "checked_ms": round(1000 * (time.perf_counter() - began - ranked_s)),
            },
        )
        answer = {"as_of": from_us(now_us).isoformat(), "algorithm": self._algorithm, "posts": posts}
        return _json(200, answer)

    def _found(self, reader: int, seen: Any, count: int) -> tuple[int, Sequence[Entry]]:
        """Return what is asked about at Bluesky, and up to when the ranker knew what happened."""
        with self._state.lock:
            now_us = self._state.known_us
            if self._behind_us(now_us) > OLDEST_US:
                raise NotNow("behind")
            if not self._ranker.knows(reader, now_us):
                raise NotNow("no likes", 200)
            answer = self._ranker.rank(reader, now_us, now_us)
            new = ~np.isin(answer.posts, seen)
            names = self._state.posts.names(answer.posts[new])
        scores = answer.scores[new].tolist()
        entries = (
            Entry(f"{_PREFIX}{name.replace('/', f'/{POST}/')}", score, ())
            for name, score in zip(names, scores, strict=True)
        )
        return now_us, list(islice(few_per_author(entries), max(count, BATCH)))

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


def _json(status: int, data: Any) -> Response:
    return Response(status, orjson.dumps(data), {"content-type": "application/json"})
