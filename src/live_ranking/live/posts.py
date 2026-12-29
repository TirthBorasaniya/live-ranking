"""The posts of the last day, found by their number or by their author."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Self

import numpy as np

from live_ranking.live.arrays import I64, U32, U64, Bools, Names, begins, find, spread, stretches
from live_ranking.live.news import Ends, Wrote
from live_ranking.live.parts import added
from live_ranking.ranking.events import NEVER


@dataclass(slots=True)
class Part:
    """The posts of an hour or of a piece of it, in the order of their numbers.

    ``by_author`` has the numbers of the rows author by author, and ``author_rows`` where those of each author
    begin. ``names`` has the names of the posts that are not hidden, and ``named`` their rows.
    """

    begin_us: int
    posts: U64
    since: U32
    until_us: I64
    languages: U32
    hidden: Bools
    author: U32
    authors: U64
    author_rows: U32
    by_author: U32
    names: Names
    named: U32

    @classmethod
    def build(cls, begin_us: int, rows: Wrote) -> Self:
        """Sort new posts. Each of them is there once."""
        order = np.argsort(rows.post)
        authors, author = np.unique(rows.author[order], return_inverse=True)
        by_author = np.argsort(author, kind="stable")
        named = np.flatnonzero(~rows.hidden[order])
        return cls(
            begin_us=begin_us,
            posts=rows.post[order],
            since=(rows.since_us[order] - begin_us).astype(np.uint32),
            until_us=rows.until_us[order],
            languages=rows.languages[order],
            hidden=rows.hidden[order],
            author=author.astype(np.uint32),
            authors=authors,
            author_rows=begins(author, len(authors)),
            by_author=by_author.astype(np.uint32),
            names=rows.name[order[named]],
            named=named.astype(np.uint32),
        )

    @classmethod
    def merged(cls, parts: Sequence[Self]) -> Self:
        return cls.build(parts[0].begin_us, Wrote.joined([part.rows() for part in parts]))

    def __len__(self) -> int:
        return len(self.posts)

    def rows(self) -> Wrote:
        name = np.zeros(len(self), self.names.dtype)
        name[self.named] = self.names
        return Wrote(
            since_us=self.since_us(np.arange(len(self))),
            until_us=self.until_us,
            post=self.posts,
            author=self.authors[self.author],
            languages=self.languages,
            hidden=self.hidden,
            name=name,
        )

    def since_us(self, rows: I64) -> I64:
        return self.begin_us + self.since[rows].astype(np.int64)

    def of_authors(self, authors: U64) -> tuple[I64, I64]:
        """Return the rows of some authors, and for each the place of its author in ``authors``."""
        place = find(self.authors, authors)
        some = np.flatnonzero(place >= 0)
        which, entries = spread(*stretches(self.author_rows, place[some]))
        return some[which], self.by_author[entries].astype(np.int64)


@dataclass(frozen=True, slots=True)
class About:
    """What is known about some posts. A post that is not known is hidden."""

    author: U64
    since_us: I64
    until_us: I64
    languages: U32
    hidden: Bools
    known: Bools


class Posts:
    """All posts of the last day."""

    def __init__(self) -> None:
        self.parts: list[Part] = []

    def take(self, begin_us: int, new: Wrote, deleted: Ends, left: Ends) -> None:
        """Take in what happened within an hour, all of it later than what is known.

        The first sighting of a post counts. Later ones, such as edits, change nothing.
        """
        _, first = np.unique(new.post, return_index=True)
        new = new.take(first)
        for part in self.parts:
            new = new.take(find(part.posts, new.post) < 0)
            place = find(part.posts, deleted.number)
            whose, rows = part.of_authors(left.account)
            np.minimum.at(part.until_us, place[place >= 0], deleted.time_us[place >= 0])
            np.minimum.at(part.until_us, rows, left.time_us[whose])
        until_us = np.minimum(deleted.next(new.post, new.since_us), left.next(new.author, new.since_us))
        self.parts = added(self.parts, Part.build(begin_us, replace(new, until_us=until_us)))

    def forget(self, before_us: int) -> None:
        """Drop the hours that began before a moment."""
        self.parts = [part for part in self.parts if part.begin_us >= before_us]

    def about(self, posts: U64) -> About:
        size = len(posts)
        found = About(
            np.zeros(size, np.uint64), np.zeros(size, np.int64), np.full(size, NEVER),
            np.zeros(size, np.uint32), np.full(size, True), np.zeros(size, bool),
        )  # fmt: skip
        for part in self.parts:
            place = find(part.posts, posts)
            some = np.flatnonzero(place >= 0)
            rows = place[some]
            found.author[some] = part.authors[part.author[rows]]
            found.since_us[some] = part.since_us(rows)
            found.until_us[some] = part.until_us[rows]
            found.languages[some] = part.languages[rows]
            found.hidden[some] = part.hidden[rows]
            found.known[some] = True
        return found

    def names(self, posts: U64) -> list[str]:
        """Return the names of some known posts that are not hidden."""
        found: list[str] = [""] * len(posts)
        for part in self.parts:
            place = find(part.posts, posts)
            some = np.flatnonzero(place >= 0)
            named = part.names[np.searchsorted(part.named, place[some])]
            for at, name in zip(some.tolist(), named.tolist(), strict=True):
                found[at] = name.decode()
        return found
