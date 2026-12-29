"""What happened on Bluesky in a stretch of time, for the live state.

Accounts and posts have the same numbers as in ``ranking.events``, and the same rules turn stored rows into
posts and likes. A live stream brings the same rows, only a few at a time.
"""

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, fields
from typing import Any, Final, Self

import duckdb
import numpy as np
import pyarrow as pa

from live_ranking.live.arrays import I64, U32, U64, Bools, Names
from live_ranking.ranking.events import (
    ACCOUNT,
    NEVER,
    POST_COLUMNS,
    POST_ROWS,
    REACTION_COLUMNS,
    REACTION_ROWS,
    REACTIONS,
    RECORD,
    table,
)

# The columns that are needed of each stored table.
COLUMNS: Final[Mapping[str, Sequence[str]]] = {
    "posts": POST_COLUMNS,
    "post_edits": POST_COLUMNS,
    **dict.fromkeys(REACTIONS, REACTION_COLUMNS),
    "deletes": ("did", "rkey", "seen_at", "collection"),
    "account_events": ("did", "seen_at", "event", "active"),
}
_WROTE: Final = f"""
SELECT post, author, array_to_string(languages, ',') AS languages, reply OR unsafe AS hidden,
    if(hidden, '', name) AS name, since_us
FROM ({POST_ROWS}) ORDER BY since_us
"""
_REACTED: Final = f"SELECT reader, post, author, record, since_us FROM ({REACTION_ROWS}) ORDER BY since_us"
_DELETED: Final = f"""
SELECT {RECORD} AS number, {ACCOUNT} AS account, epoch_us(seen_at) AS time_us FROM stored
WHERE collection = '{{kind}}' ORDER BY number, time_us
"""
_LEFT: Final = f"""
SELECT {ACCOUNT} AS number, number AS account, epoch_us(seen_at) AS time_us FROM stored
WHERE event = 'status' AND NOT active ORDER BY number, time_us
"""


class Languages:
    """Gives a number to each set of languages that posts are in. There are some thousand such sets.

    The languages of a set are joined by commas. 0 is the number of posts that name none.
    """

    def __init__(self, known: Sequence[str] = ("",)) -> None:
        self.known = list(known)
        self._numbers = {languages: number for number, languages in enumerate(known)}

    def numbers(self, sets: Sequence[str]) -> U32:
        """Return the numbers of some sets. New sets get the next ones."""
        for each in sets:
            if each not in self._numbers:
                self._numbers[each] = len(self.known)
                self.known.append(each)
        return np.array([self._numbers[each] for each in sets], np.uint32)

    def with_any(self, wanted: Set[str]) -> Bools:
        """Say for the number of each set whether it has one of some languages."""
        return np.fromiter((not wanted.isdisjoint(each.split(",")) for each in self.known), bool)

    def of(self, numbers: U32) -> set[str]:
        """Return every language of some sets."""
        return {each for number in np.unique(numbers).tolist() for each in self.known[number].split(",")}


@dataclass(frozen=True, slots=True)
class Rows:
    """Columns of the same length. Each row stands from ``since_us`` until ``until_us``."""

    since_us: I64
    until_us: I64

    def __len__(self) -> int:
        return len(self.since_us)

    def take(self, rows: I64 | Bools | slice) -> Self:
        """Return some of the rows: those with these numbers, or those for which the mask is true."""
        return type(self)(**{each.name: getattr(self, each.name)[rows] for each in fields(self)})

    @classmethod
    def joined(cls, parts: Sequence[Self]) -> Self:
        return cls(
            **{each.name: np.concatenate([getattr(p, each.name) for p in parts]) for each in fields(cls)}
        )


@dataclass(frozen=True, slots=True)
class Reacted(Rows):
    """Likes or reposts of a post, by a reader. ``record`` is the number of the like itself."""

    reader: U64
    post: U64
    author: U64
    record: U64

    @classmethod
    def none(cls) -> Self:
        times, numbers = np.empty(0, np.int64), np.empty(0, np.uint64)
        return cls(times, times, numbers, numbers, numbers, numbers)


@dataclass(frozen=True, slots=True)
class Wrote(Rows):
    """Posts. ``languages`` has the number of a set of languages, and ``name`` is "account/key".

    Hidden posts, which are replies and what their authors marked as unsafe, are never offered. They have no
    name.
    """

    post: U64
    author: U64
    languages: U32
    hidden: Bools
    name: Names


@dataclass(frozen=True, slots=True)
class Ends:
    """When records were deleted or accounts left, in the order of their numbers and then of time."""

    number: U64
    account: U64
    time_us: I64

    def next(self, numbers: U64, from_us: I64) -> I64:
        """Return for each number the first time from a moment on, or NEVER."""
        place, found = np.searchsorted(self.number, numbers), np.full(len(numbers), NEVER)
        open_ = np.arange(len(numbers))
        while len(open_ := open_[place[open_] < len(self.number)]):
            open_ = open_[self.number[place[open_]] == numbers[open_]]
            time_us = self.time_us[place[open_]]
            late = time_us >= from_us[open_]
            found[open_[late]] = time_us[late]
            open_ = open_[~late]
            place[open_] += 1
        return found

    def take(self, some: Bools) -> "Ends":
        return Ends(self.number[some], self.account[some], self.time_us[some])


@dataclass(frozen=True, slots=True)
class News:
    """Everything that happened from ``from_us`` until just before ``before_us``. Rows are in order of time.

    ``languages`` has the sets of languages that the posts refer to by number. ``reactions`` has the likes and
    the reposts, and ``deleted`` the deletes of posts, likes and reposts.
    """

    from_us: int
    before_us: int
    languages: Sequence[str]
    posts: Wrote
    reactions: Mapping[str, Reacted]
    deleted: Mapping[str, Ends]
    left: Ends

    def between(self, from_us: int, before_us: int) -> "News":
        def rows[R: Rows](of: R) -> R:
            return of.take(slice(*np.searchsorted(of.since_us, [from_us, before_us])))

        def ends(of: Ends) -> Ends:
            return of.take((of.time_us >= from_us) & (of.time_us < before_us))

        return News(
            from_us,
            before_us,
            self.languages,
            rows(self.posts),
            {kind: rows(each) for kind, each in self.reactions.items()},
            {kind: ends(each) for kind, each in self.deleted.items()},
            ends(self.left),
        )


def read(
    con: duckdb.DuckDBPyConnection, stored: Mapping[str, pa.Table], from_us: int, before_us: int
) -> News:
    """Turn rows as they are stored into news. ``stored`` has a table for each of COLUMNS."""
    languages = Languages()

    def asked(name: str, query: str) -> pa.Table:
        con.register("stored", stored[name])
        found = table(con, query)
        con.unregister("stored")
        return found

    def numbers(found: pa.Table) -> dict[str, Any]:
        return {name: found[name].to_numpy() for name in found.column_names}

    def wrote(name: str) -> Wrote:
        found = asked(name, _WROTE)
        coded = found["languages"].combine_chunks().dictionary_encode()
        in_languages = languages.numbers(coded.dictionary.to_pylist())[coded.indices.to_numpy()]
        named = np.array(found["name"].to_pylist(), np.bytes_)
        plain = numbers(found.drop_columns(["languages", "name"]))
        return Wrote(**plain, until_us=_never(found), languages=in_languages, name=named)

    def reacted(name: str) -> Reacted:
        found = asked(name, _REACTED)
        return Reacted(**numbers(found), until_us=_never(found))

    posts = Wrote.joined([wrote("posts"), wrote("post_edits")])
    kinds = ("post", *REACTIONS.values())
    return News(
        from_us,
        before_us,
        languages.known,
        posts.take(np.argsort(posts.since_us, kind="stable")),
        {kind: reacted(name) for name, kind in REACTIONS.items()},
        {kind: Ends(**numbers(asked("deletes", _DELETED.format(kind=kind)))) for kind in kinds},
        Ends(**numbers(asked("account_events", _LEFT))),
    )


def _never(rows: pa.Table) -> I64:
    return np.full(rows.num_rows, NEVER)
