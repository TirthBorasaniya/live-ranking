"""The feed that has a list for each reader. The ranker makes it, in a process or on a machine of its own.

Bluesky waits five seconds for an answer, so every step has a limit. Whatever goes wrong, ``NotPersonal`` says
why, and the reader gets the popular posts.
"""

import logging
from collections.abc import Collection
from datetime import datetime
from functools import partial
from typing import Final

import httpx
import orjson

from live_ranking.feed.history import History, Shown, visit
from live_ranking.feed.limits import within
from live_ranking.feed.lists import Entry, RankedList

log = logging.getLogger(__name__)

# Where the ranker answers, and the name of its way to rank. The name of the model follows.
RANK: Final = "/rank"
ALGORITHM: Final = "personal-1"
# The posts of a visit. Popular ones follow for those who read on.
LENGTH: Final = 100
# The limits in seconds: for checking the reader's token, for looking up what the reader has seen, for the
# ranker, and for writing down what is shown. Together they leave a second for the way to Bluesky and back.
TOKEN_S: Final = 1.5
SEEN_S: Final = 0.4
RANKER_S: Final = 1.5
KEEPING_S: Final = 0.6


class NotPersonal(Exception):
    """There is no list for this reader now. The message says why, in a few words for the log."""


class Ranker:
    """Asks the ranker for the posts of one reader."""

    def __init__(self, address: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url=address,
            timeout=RANKER_S,
            limits=httpx.Limits(keepalive_expiry=60),
            transport=transport,
        )

    def ask(self, reader: str, seen: Collection[str], count: int) -> tuple[datetime, str, tuple[Entry, ...]]:
        """Return up to when the ranker knew what happened, the name of its method, and the posts."""
        question = orjson.dumps({"reader": reader, "seen": list(seen), "count": count})
        try:
            answer = orjson.loads(within(RANKER_S, partial(self._http.post, RANK, content=question)).content)
            if "reason" in answer:
                raise NotPersonal(str(answer["reason"]))
            entries = tuple(Entry(uri, score, ()) for uri, score in answer["posts"])
            return datetime.fromisoformat(answer["as_of"]), str(answer["algorithm"]), entries
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError) as error:
            raise NotPersonal("no answer") from error


class Personal:
    """Makes a list when a visit begins, and finds it again for the next pages."""

    def __init__(self, feed_uri: str, ranker: Ranker, history: History) -> None:
        self.feed_uri = feed_uri
        self._ranker = ranker
        self._history = history

    def begin(self, reader: str, at: datetime, request_id: str, *, look_only: bool) -> RankedList:
        """Return a new list for a reader, without posts that the reader has seen here in the last day.

        Apps look every minute whether there are new posts. Nobody sees what they get with ``look_only``, so
        a single post is enough.
        """
        try:
            seen = self._history.seen(reader, at, within_s=SEEN_S)
        except Exception as error:  # any failure of storage, and it must not end the visit
            log.warning("seen posts are not known", extra={"kind": type(error).__name__})
            seen = set()
        as_of, algorithm, entries = self._ranker.ask(reader, seen, 1 if look_only else LENGTH)
        if not entries:
            raise NotPersonal("nothing new")
        return RankedList(visit(at, request_id), as_of, algorithm, entries)

    def keep(
        self, reader: str, at: datetime, request_id: str, page: Shown, ranked: RankedList | None = None
    ) -> None:
        """Write down a page, and with the first one of a visit also its list, for the next pages.

        If that fails, the page is shown all the same, and the next ones have popular posts.
        """

        def write() -> None:
            if ranked:
                self._history.keep(reader, at, request_id, ranked)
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
        return kept
