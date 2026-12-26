"""The log of what readers were shown and what they did with it.

This is the one record that no archive has, and the most private one here: it says what people read. Account
ids are replaced by codes that only the holder of the key can link back. Each request is one file in the
folder of its reader, so everything about a reader can be found and removed without opening any file.
"""

import hmac
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Final

import orjson

from live_ranking.objects import Objects

FOLDER: Final = "readers/"


@dataclass(frozen=True, slots=True)
class Shown:
    """One page of the feed. ``posts`` holds the rank in the list and the address of each post, in order."""

    list_version: str
    algorithm: str
    languages: Sequence[str]
    posts: Sequence[tuple[int, str]]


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
