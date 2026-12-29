"""The log of what readers were shown and what they did with it.

This is the one record that no archive has, and the most private one here: it says what people read. Account
ids are replaced by codes that only the holder of the key can link back. Each request is one file in the
folder of its reader, so everything about a reader can be found and removed without opening any file.
"""

import hmac
import re
import secrets
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Final

import orjson

from live_ranking.feed.lists import RankedList, packed, unpacked
from live_ranking.objects import Objects

FOLDER: Final = "readers/"
# What a visit is called: its day, its time and the number of its first request.
VISIT: Final = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{12})-([0-9a-f]{32})")
DAY: Final = timedelta(days=1)
# Apps report every few seconds what was seen, so one day of a busy reader has hundreds of reports.
_REPORTS: Final = 500
_READING: Final = ThreadPoolExecutor(16, "reports")


def visit(at: datetime, request_id: str) -> str:
    """Name a visit, so that its list can be found by the name and the reader."""
    return f"{at.astimezone(UTC):%Y%m%dT%H%M%S%f}-{request_id}"


@dataclass(frozen=True, slots=True)
class Shown:
    """One page of a feed. ``posts`` holds the rank in the list and the address of each post, in order.

    ``reason`` says why a reader got popular posts in the feed that is personal.
    """

    feed: str
    list_version: str
    algorithm: str
    languages: Sequence[str]
    posts: Sequence[tuple[int, str]]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Reaction:
    """What the reader's app reported about one post. ``request_id`` names the page that the post was on."""

    event: str
    uri: str
    request_id: str


class History:
    """Writes the log, and removes readers from it."""

    def __init__(self, objects: Objects, key: bytes) -> None:
        if len(key) < 32:
            raise ValueError("the key for reader codes is too short")
        self._objects = objects
        self._key = key

    def code(self, did: str) -> str:
        """Return the code that stands for an account."""
        return hmac.new(self._key, did.encode(), sha256).hexdigest()[:32]

    def shown(self, did: str, at: datetime, request_id: str, page: Shown) -> None:
        """Record a page that is about to be sent."""
        self._write(
            did,
            at,
            f"{request_id}-shown",
            {
                "request": request_id,
                "feed": page.feed,
                "reason": page.reason,
                "list": page.list_version,
                "algorithm": page.algorithm,
                "languages": list(page.languages),
                "posts": list(page.posts),
            },
        )

    def reacted(self, did: str, at: datetime, reactions: Iterable[Reaction]) -> None:
        """Record what an app reported, all of it from one request."""
        rows = [[each.event, each.uri, each.request_id] for each in reactions]
        self._write(did, at, f"{secrets.token_hex(8)}-reacted", {"reactions": rows})

    def keep(self, did: str, at: datetime, request_id: str, ranked: RankedList) -> None:
        """Store the list of a visit. Its later pages come from it."""
        self._write(did, at, f"{request_id}-list", {"list": ranked.version, **packed(ranked)})

    def kept(self, did: str, version: str) -> RankedList | None:
        """Return the list of a visit of the same reader, or None if there is none."""
        if not (found := VISIT.fullmatch(version)):
            raise ValueError("not a visit")
        year, month, day, at, request_id = found.groups()
        data = self._objects.read(
            f"{FOLDER}{self.code(did)}/{year}-{month}-{day}/{at}-{request_id}-list.json"
        )
        return None if data is None else unpacked(version, data)

    def seen(self, did: str, now: datetime, *, within_s: float) -> set[str]:
        """Return the posts that the reader's app reported in the last day.

        The newest reports are read first. Those that take longer than ``within_s`` are left out.
        """
        end, found = time.monotonic() + within_s, set[str]()
        folder, since = f"{FOLDER}{self.code(did)}/", now.astimezone(UTC) - DAY
        first = f"{folder}{since:%Y-%m-%d}/{since:%H%M%S%f}"

        def reports() -> list[str]:
            days = (f"{folder}{day.astimezone(UTC):%Y-%m-%d}/" for day in (since, now))
            keys = (item.key for day in days for item in self._objects.items(day))
            return sorted((k for k in keys if k >= first and k.endswith("-reacted.json")), reverse=True)

        try:
            keys = _READING.submit(reports).result(within_s)[:_REPORTS]
            for data in _READING.map(self._objects.read, keys, timeout=end - time.monotonic()):
                found |= {uri for _, uri, _ in orjson.loads(data)["reactions"]} if data else set()
        except TimeoutError:
            pass
        return found

    def forget(self, dids: Iterable[str]) -> int:
        """Remove everything about these accounts and return how many of them had any records."""
        known = set(self._objects.folders(FOLDER))
        gone = known & {self.code(did) for did in dids} if known else set()
        for code in gone:
            self._objects.remove([item.key for item in self._objects.items(f"{FOLDER}{code}/")])
        return len(gone)

    def _write(self, did: str, at: datetime, name: str, data: dict[str, object]) -> None:
        at, code = at.astimezone(UTC), self.code(did)
        body = {"reader": code, "at": at.isoformat(timespec="milliseconds"), **data}
        self._objects.write(f"{FOLDER}{code}/{at:%Y-%m-%d}/{at:%H%M%S%f}-{name}.json", orjson.dumps(body))
