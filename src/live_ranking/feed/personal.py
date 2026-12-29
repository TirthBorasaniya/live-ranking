"""The feed that has a list for each reader. The ranker makes it, in a process or on a machine of its own.

Bluesky waits five seconds for an answer, so every step has a limit. Whatever goes wrong, ``NotPersonal`` says
why, and the reader gets the popular posts.
"""

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from random import Random, SystemRandom
from typing import Any, Final

import httpx
import orjson

from live_ranking.feed.history import History, Shown
from live_ranking.feed.limits import within
from live_ranking.feed.lists import Entry, RankedList
from live_ranking.feed.visits import Visit, named

log = logging.getLogger(__name__)

# Where the ranker answers, and the name of its way to rank. The name of the model follows.
RANK: Final = "/rank"
ALGORITHM: Final = "personal-1"
# The posts of a visit. Popular ones follow for those who read on.
LENGTH: Final = 100
# The limits in seconds: for checking the reader's token, for looking up the popular posts and what the reader
# has seen, for the ranker, and for writing down what is shown. Together they leave most of a second for the
# way to Bluesky and back.
TOKEN_S: Final = 1.5
POPULAR_S: Final = 0.2
SEEN_S: Final = 0.4
RANKER_S: Final = 1.5
KEEPING_S: Final = 0.6


class NotPersonal(Exception):
    """There is no list for this reader now. The message says why, in a few words for the log."""


@dataclass(frozen=True, slots=True)
class Found:
    """What the ranker says: a list, what its model knew about each post, and which popular posts fit, too."""

    own: RankedList
    numbers: Mapping[str, Any]
    fitting: Sequence[str]


class Ranker:
    """Asks the ranker for the posts of one reader."""

    def __init__(self, address: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url=address,
            timeout=RANKER_S,
            limits=httpx.Limits(keepalive_expiry=60),
            transport=transport,
        )

    def ask(self, reader: str, seen: Collection[str], popular: Sequence[str], count: int) -> Found:
        question = {"reader": reader, "seen": list(seen), "popular": popular, "count": count}
        ask = partial(self._http.post, RANK, content=orjson.dumps(question))
        try:
            answer = orjson.loads(within(RANKER_S, ask).content)
            if "reason" in answer:
                raise NotPersonal(str(answer["reason"]))
            entries = tuple(Entry(uri, score, ()) for uri, score in answer["posts"])
            as_of = datetime.fromisoformat(answer["as_of"])
            own = RankedList("", as_of, str(answer["algorithm"]), entries)
            return Found(own, dict(answer["numbers"]), tuple(answer["popular"]))
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError) as error:
            raise NotPersonal("no answer") from error


class Personal:
    """Makes a list when a visit begins, and finds it again for the next pages.

    ``draw`` decides which visits are mixed, and who goes first in them.
    """

    def __init__(
        self, feed_uri: str, ranker: Ranker, history: History, *, draw: Random | None = None
    ) -> None:
        self.feed_uri = feed_uri
        self._ranker = ranker
        self._history = history
        self._draw = draw or SystemRandom()

    def begin(
        self,
        reader: str,
        at: datetime,
        request_id: str,
        popular: RankedList | None = None,
        *,
        count: int = LENGTH,
    ) -> Visit:
        """Begin a visit, without posts that the reader has seen here in the last day.

        ``popular`` has the popular posts in the languages of the reader. Without them, no list is mixed.
        """
        try:
            seen = self._history.seen(reader, at, within_s=SEEN_S)
        except Exception as error:  # any failure of storage, and it must not end the visit
            log.warning("seen posts are not known", extra={"kind": type(error).__name__})
            seen = set()
        uris = [entry.uri for entry in popular.entries] if popular else []
        found = self._ranker.ask(reader, seen, uris, count)
        if not found.own.entries:
            raise NotPersonal("nothing new")
        name = named(at, request_id)
        return Visit.begin(name, found.own, found.numbers, popular, found.fitting, self._draw)

    def keep(
        self, reader: str, at: datetime, request_id: str, page: Shown, visit: Visit | None = None
    ) -> None:
        """Write down a page, and with the first one of a visit also its lists, for the next pages.

        If that fails, the page is shown all the same, and the next ones have popular posts.
        """

        def write() -> None:
            if visit:
                self._history.keep(reader, at, request_id, visit)
            self._history.shown(reader, at, request_id, page)

        try:
            within(KEEPING_S, write)
        except Exception as error:  # any failure of storage
            log.error("log failed", extra={"kind": type(error).__name__})

    def go_on(self, reader: str, version: str) -> RankedList:
        """Return the list with which a visit of this reader began."""
        try:
            kept = within(KEEPING_S, partial(self._history.kept, reader, version))
        except Exception as error:  # any failure of storage
            log.warning("could not read a kept list", extra={"kind": type(error).__name__})
            kept = None
        if kept is None:
            raise NotPersonal("list gone")
        return kept.shown()
