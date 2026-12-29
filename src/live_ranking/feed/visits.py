"""A visit to the personal feed: the list for the reader, the popular one, and what the reader gets of them.

In half of the visits, both lists take turns. In each round, both name their best post that is not there yet,
and a coin decides which one goes first. So both have the same places on average. A like then counts for the
list that brought the post.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from random import Random
from typing import Any, Final, Self

import orjson

from live_ranking.feed.lists import Entry, RankedList

# What a visit is called: its day, its time and the number of its first request.
VISIT: Final = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{12})-([0-9a-f]{32})")
MIXED: Final = 0.5
# The two lists, and the names under which they are written down.
OWN: Final = "personal"
POPULAR: Final = "popular"

# Which list brings a post, and the place that the post has there. Places count from 0.
type Turn = tuple[str, int]


def named(at: datetime, request_id: str) -> str:
    """Name a visit, so that its list can be found by the name and the reader."""
    return f"{at.astimezone(UTC):%Y%m%dT%H%M%S%f}-{request_id}"


def take_turns(own: Sequence[str], popular: Sequence[str], draw: Random) -> list[Turn]:
    """Return who brings each post of a mixed list. It ends with the last round in which both have a post."""
    rest = {OWN: enumerate(own), POPULAR: enumerate(popular)}
    there, turns = set[str](), list[Turn]()
    while True:
        first = draw.random() < 0.5
        both = list[Turn]()
        for name in (OWN, POPULAR) if first else (POPULAR, OWN):
            place, post = next(((at, each) for at, each in rest[name] if each not in there), (0, None))
            if post is None:
                return turns
            there.add(post)
            both.append((name, place))
        turns += both


@dataclass(frozen=True, slots=True)
class Visit:
    """Both lists of a visit, and which of their posts the reader gets, in order.

    ``numbers`` has what the model knew about each post of the reader's own list, under "names" and "values".
    """

    name: str
    as_of: datetime
    algorithm: str
    own: tuple[Entry, ...]
    numbers: Mapping[str, Any]
    popular_version: str | None
    popular: tuple[str, ...]
    turns: tuple[Turn, ...]

    @classmethod
    def begin(
        cls,
        name: str,
        own: RankedList,
        numbers: Mapping[str, Any],
        popular: RankedList | None,
        fitting: Sequence[str],
        draw: Random,
    ) -> Self:
        """Decide what the reader gets. ``fitting`` has those of the popular posts that fit the reader."""
        turns = [(OWN, place) for place in range(len(own.entries))]
        algorithm = own.algorithm
        if popular and fitting and draw.random() < MIXED:
            turns = take_turns([entry.uri for entry in own.entries], fitting, draw)
            algorithm = f"{own.algorithm}+{popular.algorithm}"
        version = popular.version if popular else None
        return cls(name, own.as_of, algorithm, own.entries, numbers, version, tuple(fitting), tuple(turns))

    @property
    def mixed(self) -> bool:
        return any(name == POPULAR for name, _ in self.turns)

    def brought_by(self) -> dict[str, str]:
        """Return for each post that the reader gets, in order, which list brought it."""
        posts = {OWN: [entry.uri for entry in self.own], POPULAR: self.popular}
        return {posts[name][place]: name for name, place in self.turns}

    def shown(self) -> RankedList:
        """Return what the reader gets."""
        entries = tuple(Entry(uri, 0, ()) for uri in self.brought_by())
        return RankedList(self.name, self.as_of, self.algorithm, entries)

    def packed(self) -> dict[str, Any]:
        """Return the visit in the form in which it is stored."""
        return {
            "list": self.name,
            "as_of": self.as_of.isoformat(),
            "algorithm": self.algorithm,
            "mixed": self.mixed,
            "own": [(entry.uri, round(entry.score, 3)) for entry in self.own],
            "numbers": self.numbers,
            "popular_list": self.popular_version,
            "popular": self.popular,
            "turns": self.turns,
        }

    @classmethod
    def unpacked(cls, data: bytes) -> Self:
        found = orjson.loads(data)
        return cls(
            found["list"],
            datetime.fromisoformat(found["as_of"]),
            found["algorithm"],
            tuple(Entry(uri, score, ()) for uri, score in found["own"]),
            found["numbers"],
            found["popular_list"],
            tuple(found["popular"]),
            tuple((name, place) for name, place in found["turns"]),
        )
