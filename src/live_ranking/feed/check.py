"""Asks Bluesky which candidate posts still exist and are safe to show to everyone.

The tables are up to an hour old, and moderators label most unsafe posts themselves. So the last word on every
post comes from the service that will show it.
"""

import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any, Final

import httpx

from live_ranking.feed.popular import UNSAFE
from live_ranking.sources.retry import backoff

log = logging.getLogger(__name__)

APPVIEW: Final = "https://public.api.bsky.app"
MODERATION: Final = "did:plc:ar7c4by46qjdydhdevvrndac"  # Bluesky's own moderation service
BATCH: Final = 25
AT_ONCE: Final = 4
ATTEMPTS: Final = 4


# The posts of a question, and what Bluesky knows about those that exist.
type _Answer = tuple[Sequence[str], list[dict[str, Any]]]


class CheckFailed(Exception):
    """The posts could not be checked. An unchecked list must not be published."""


class PostCheck:
    """Looks posts up in Bluesky's public API, which needs no account."""

    def __init__(
        self,
        *,
        patience_s: float = 15,
        attempts: int = ATTEMPTS,
        hurry_s: float | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Each of the ``attempts`` may take ``patience_s``.

        Usually, all questions have to be answered. With ``hurry_s``, half of them are enough. The check then
        waits longer than that only for this half, and the posts in the other questions count as not passed.
        """
        self._http = httpx.Client(
            base_url=f"{APPVIEW}/xrpc/",
            timeout=httpx.Timeout(patience_s, connect=min(patience_s, 5)),
            # A new connection takes as long as the question itself.
            limits=httpx.Limits(keepalive_expiry=60),
            transport=transport,
        )
        self._attempts = attempts
        self._hurry_s = hurry_s
        self._sleep = sleep
        self.dropped: Counter[str] = Counter()

    def close(self) -> None:
        self._http.close()

    def passed(self, uris: Iterable[str]) -> set[str]:
        """Return the posts that exist and are safe to show, going by their labels and their author's."""
        every = list(uris)
        count = math.ceil(len(every) / BATCH)
        pool = ThreadPoolExecutor(AT_ONCE)
        # Each question has posts from all places of a list. If one stays open, the best are not all gone.
        questions = [pool.submit(self._ask, every[first::count]) for first in range(count)]
        pool.shutdown(wait=False)
        kept = set()
        for asked, posts in self._answers(questions):
            found = {post["uri"]: post for post in posts}
            for uri in asked:
                reason = _reason(found.get(uri))
                if reason:
                    self.dropped[reason] += 1
                else:
                    kept.add(uri)
        return kept

    def _answers(self, questions: Sequence[Future[_Answer]]) -> list[_Answer]:
        """Wait for the answers, and return those that count. Raises if they are not enough."""
        if self._hurry_s is not None:
            done, _ = wait(questions, self._hurry_s)
            early = [each.result() for each in questions if each in done and not each.exception()]
            if 2 * len(early) >= len(questions):
                return early
        wait(questions)
        failed = [error for each in questions if (error := each.exception())]
        if failed and (self._hurry_s is None or 2 * len(failed) > len(questions)):
            raise failed[0]
        return [each.result() for each in questions if not each.exception()]

    def _ask(self, uris: Sequence[str]) -> _Answer:
        for attempt in range(1, self._attempts + 1):
            try:
                response = self._http.get("app.bsky.feed.getPosts", params=[("uris", uri) for uri in uris])
                response.raise_for_status()
                if MODERATION not in response.headers.get("atproto-content-labelers", ""):
                    raise CheckFailed("Bluesky answered without its moderation labels")
                return uris, list(response.json()["posts"])
            except (httpx.HTTPError, ValueError, KeyError) as error:
                if attempt == self._attempts:
                    raise CheckFailed(f"Bluesky did not answer: {type(error).__name__}") from error
                self._sleep(backoff(attempt))
        raise AssertionError("unreachable")


def _reason(post: dict[str, Any] | None) -> str | None:
    """Return why a post may not be listed, or None if it may."""
    if post is None:
        return "gone"
    labels = [*(post.get("labels") or []), *(post["author"].get("labels") or [])]
    if any(label.get("src") == MODERATION for label in labels):
        return "labelled by moderation"
    # Authors also label themselves with harmless things, such as being a bot.
    if any(label.get("val") in UNSAFE for label in labels):
        return "labelled by the author"
    return None
