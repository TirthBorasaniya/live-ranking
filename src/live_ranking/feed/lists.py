"""Ranked lists as files. A version never changes, so all pages of a visit come from the same list."""

import hashlib
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from typing import Any, Final

import orjson

from live_ranking.objects import Objects

log = logging.getLogger(__name__)

FOLDER: Final = "feed/popular/"
CURRENT: Final = FOLDER + "current.json"
VERSION: Final = re.compile(r"[0-9]{8}T[0-9]{2}-[0-9a-f]{8}")
# How long the service goes on with the list it has before it looks for a newer one.
LOOK_AGAIN_S: Final = 60.0
# Two posts of one author are enough for one list.
PER_AUTHOR: Final = 2
# The app loads this many posts at a time. A language with fewer would leave its readers with half a screen.
ENOUGH: Final = 30
KEPT: Final = 3


class NoList(Exception):
    """No list has been published yet, or storage does not answer."""


@dataclass(frozen=True, slots=True)
class Entry:
    uri: str
    score: float
    languages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RankedList:
    version: str
    as_of: datetime
    algorithm: str
    entries: tuple[Entry, ...]

    def page(
        self, languages: Collection[str], start: int, limit: int
    ) -> tuple[list[tuple[int, Entry]], int | None]:
        """Return up to ``limit`` posts in one of the languages from rank ``start`` on, and where to go on.

        Without languages, or if they have too few posts for a visit, every post qualifies.
        """
        wanted = set(languages)
        matches = (True for entry in self.entries if wanted.intersection(entry.languages))
        if sum(islice(matches, ENOUGH)) < ENOUGH:
            wanted.clear()
        rest = enumerate(islice(self.entries, start, None), start)
        matching = (
            (rank, entry) for rank, entry in rest if not wanted or wanted.intersection(entry.languages)
        )
        found = list(islice(matching, limit + 1))
        return found[:limit], found[limit][0] if len(found) > limit else None


def few_per_author(entries: Iterable[Entry], per_author: int = PER_AUTHOR) -> Iterator[Entry]:
    """Yield the entries in their order, but only the first ones of each account."""
    seen: Counter[str] = Counter()
    for entry in entries:
        author = entry.uri.split("/")[2]
        seen[author] += 1
        if seen[author] <= per_author:
            yield entry


def compose(
    as_of: datetime, algorithm: str, entries: Iterable[Entry], *, per_author: int = PER_AUTHOR
) -> RankedList:
    """Build a list in the given order, with at most ``per_author`` posts by one account."""
    kept = list(few_per_author(entries, per_author))
    digest = hashlib.sha256(orjson.dumps([algorithm, _rows(kept)])).hexdigest()[:8]
    return RankedList(f"{as_of.astimezone(UTC):%Y%m%dT%H}-{digest}", as_of, algorithm, tuple(kept))


def publish(objects: Objects, ranked: RankedList) -> None:
    """Store a list and make it the current one. Its content is in place before anything points to it."""
    objects.write(_key(ranked.version), orjson.dumps(packed(ranked)))
    objects.write(CURRENT, orjson.dumps({"version": ranked.version}))


class Lists:
    """Reads published lists and keeps the last few in memory."""

    def __init__(self, objects: Objects, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._objects = objects
        self._clock = clock
        self._known: dict[str, RankedList] = {}
        self._current: RankedList | None = None
        self._looked_at = float("-inf")

    def current(self) -> RankedList:
        """Return the newest list. If storage fails, the last good one stays in use."""
        now = self._clock()
        if self._current is None or now - self._looked_at >= LOOK_AGAIN_S:
            try:
                pointer = self._objects.read(CURRENT)
                newest = self.version(orjson.loads(pointer)["version"]) if pointer else None
                self._current = newest or self._current
                self._looked_at = now
            except Exception as error:  # any failure of storage, and it must not end the visit
                log.warning("could not look for a newer list", extra={"kind": type(error).__name__})
        if self._current is None:
            raise NoList("no list has been published yet")
        return self._current

    def of_visit(self, version: str | None) -> RankedList:
        """Return the list that a visit began with, or the newest one if that list is gone.

        S3 answers "forbidden" for a missing file, unless the function may list the whole bucket. So a list
        that cannot be read counts as gone, whatever the reason.
        """
        if version is not None:
            try:
                if found := self.version(version):
                    return found
            except Exception as error:  # any failure of storage
                log.warning("could not read an older list", extra={"kind": type(error).__name__})
        return self.current()

    def version(self, version: str) -> RankedList | None:
        """Return one version, or None if it is no longer stored."""
        if not VERSION.fullmatch(version):
            raise ValueError("not a list version")
        if version not in self._known:
            data = self._objects.read(_key(version))
            if data is None:
                return None
            while len(self._known) >= KEPT:
                self._known.pop(next(iter(self._known)))
            self._known[version] = unpacked(version, data)
        return self._known[version]


def packed(ranked: RankedList) -> dict[str, Any]:
    """Return a list in the form in which it is stored."""
    return {
        "as_of": ranked.as_of.isoformat(), "algorithm": ranked.algorithm, "posts": _rows(ranked.entries),
    }  # fmt: skip


def unpacked(version: str, data: bytes) -> RankedList:
    found = orjson.loads(data)
    entries = tuple(Entry(uri, score, tuple(languages)) for uri, score, languages in found["posts"])
    return RankedList(version, datetime.fromisoformat(found["as_of"]), found["algorithm"], entries)


def _key(version: str) -> str:
    return f"{FOLDER}versions/{version}.json"


def _rows(entries: Iterable[Entry]) -> list[tuple[str, float, tuple[str, ...]]]:
    return [(entry.uri, round(entry.score, 3), entry.languages) for entry in entries]
