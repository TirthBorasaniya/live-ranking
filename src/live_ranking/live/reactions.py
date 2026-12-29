"""The likes or the reposts of the last day, found by post, by author or by reader."""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, Self

import numpy as np

from live_ranking.live.arrays import (
    I64,
    U32,
    U64,
    Bools,
    Floats,
    begins,
    cut,
    find,
    groups,
    spread,
    stretches,
)
from live_ranking.live.news import Ends, Reacted
from live_ranking.live.parts import added
from live_ranking.ranking.events import NEVER
from live_ranking.ranking.protocol import HOUR_US

# The lower half of a number.
HALF: Final = 0xFFFFFFFF

type Pair = tuple[int, int]


@dataclass(slots=True)
class Part:
    """The reactions of an hour or of a piece of it.

    The rows are in the order of posts, and for each post in the order of time. ``post_rows`` says where the
    rows of each post begin. ``by_reader`` has the numbers of the rows reader by reader, and ``reader_rows``
    where those of each reader begin. ``by_author`` and ``author_posts`` do the same for authors and posts.

    ``since`` counts from the beginning of the hour, so that it fits into four bytes. So does ``record``, the
    lower half of the number of a like. It only has to tell the likes of one reader apart.
    """

    begin_us: int
    posts: U64
    post_rows: U32
    since: U32
    reader: U32
    record: U32
    readers: U64
    reader_rows: U32
    by_reader: U32
    author: U32
    authors: U64
    author_posts: U32
    by_author: U32
    ended: Bools
    # The rows that no longer stand, in order, and since when.
    gone: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    gone_us: I64 = field(default_factory=lambda: np.empty(0, np.int64))

    @classmethod
    def build(cls, begin_us: int, rows: Reacted) -> Self:
        order = np.lexsort((rows.since_us, rows.post))
        posts, post_rows = groups(rows.post[order])
        readers, reader = np.unique(rows.reader[order], return_inverse=True)
        by_reader = np.argsort(reader, kind="stable")
        authors, author = np.unique(rows.author[order[post_rows[:-1]]], return_inverse=True)
        by_author = np.argsort(author, kind="stable")
        part = cls(
            begin_us=begin_us,
            posts=posts,
            post_rows=post_rows.astype(np.uint32),
            since=(rows.since_us[order] - begin_us).astype(np.uint32),
            reader=reader.astype(np.uint32),
            record=rows.record[order].astype(np.uint32),
            readers=readers,
            reader_rows=begins(reader, len(readers)),
            by_reader=by_reader.astype(np.uint32),
            author=author.astype(np.uint32),
            authors=authors,
            author_posts=begins(author, len(authors)),
            by_author=by_author.astype(np.uint32),
            ended=np.zeros(len(order), bool),
        )
        until_us = rows.until_us[order]
        gone = np.flatnonzero(until_us != NEVER)
        part.end(gone, until_us[gone])
        return part

    @classmethod
    def merged(cls, parts: Sequence[Self]) -> Self:
        return cls.build(parts[0].begin_us, Reacted.joined([part.rows() for part in parts]))

    def __len__(self) -> int:
        return len(self.since)

    def rows(self) -> Reacted:
        """Return the rows as they came, except that ``record`` has only its lower half."""
        until_us = np.full(len(self), NEVER)
        until_us[self.gone] = self.gone_us
        many = np.diff(self.post_rows)
        return Reacted(
            since_us=self.begin_us + self.since.astype(np.int64),
            until_us=until_us,
            reader=self.readers[self.reader],
            post=np.repeat(self.posts, many),
            author=np.repeat(self.authors[self.author], many),
            record=self.record.astype(np.uint64),
        )

    def end(self, rows: I64, at_us: I64) -> None:
        """Say that some rows ended. For a row that ended before, or is named twice, the first time counts."""
        early = np.argsort(at_us, kind="stable")
        rows, first = np.unique(rows[early], return_index=True)
        new = ~self.ended[rows]
        rows, at_us = rows[new], at_us[early[first[new]]]
        if len(rows):
            self.ended[rows] = True
            place = np.searchsorted(self.gone, rows)
            self.gone, self.gone_us = np.insert(self.gone, place, rows), np.insert(self.gone_us, place, at_us)

    def stands(self, rows: I64, at_us: int) -> Bools:
        """Say which of some rows still stood at a moment. All of them began before it."""
        found = ~self.ended[rows]
        if not found.all():
            some = np.flatnonzero(~found)
            found[some] = self.gone_us[np.searchsorted(self.gone, rows[some])] >= at_us
        return found

    def since_us(self, rows: I64) -> I64:
        return self.begin_us + self.since[rows].astype(np.int64)

    def of_readers(self, readers: U64) -> tuple[I64, I64]:
        """Return the rows of some readers, and before them the place of their reader in ``readers``."""
        place = find(self.readers, readers)
        some = np.flatnonzero(place >= 0)
        which, entries = spread(*stretches(self.reader_rows, place[some]))
        return some[which], self.by_reader[entries].astype(np.int64)

    def of_posts(self, posts: U64) -> tuple[I64, I64, I64]:
        """Return the stretches of rows of some posts, [first, last), and before them whose they are."""
        place = find(self.posts, posts)
        some = np.flatnonzero(place >= 0)
        return some, *stretches(self.post_rows, place[some])

    def of_authors(self, authors: U64) -> tuple[I64, I64, I64]:
        """Return the stretches of rows of all posts of some authors, and before them whose they are."""
        place = find(self.authors, authors)
        some = np.flatnonzero(place >= 0)
        which, entries = spread(*stretches(self.author_posts, place[some]))
        return some[which], *stretches(self.post_rows, self.by_author[entries])

    def of_pair(self, reader: int, post: int) -> I64:
        """Return the rows of one reader for one post."""
        _, rows = self.of_readers(np.array([reader], np.uint64))
        _, first, last = self.of_posts(np.array([post], np.uint64))
        return rows[(rows >= first[0]) & (rows < last[0])] if len(first) else rows[:0]

    def place_of_post(self, rows: I64) -> I64:
        """Return where the post of each row is in ``posts``."""
        return np.searchsorted(self.post_rows, rows.astype(np.uint32), side="right") - 1

    def start(self, first: I64, last: I64, at_us: int | I64) -> I64:
        """Return where in each stretch the first reaction is that came at ``at_us`` or later."""
        at = np.broadcast_to(np.clip(np.asarray(at_us) - self.begin_us, 0, HOUR_US), first.shape)
        if not len(at) or at.max() == 0:
            return first
        return last if at.min() == HOUR_US else cut(self.since, first, last, at)

    def count(self, first: I64, last: I64, from_us: int, before_us: int, at_us: int) -> I64:
        """Count in each stretch the reactions in [from_us, before_us) that still stood at ``at_us``."""
        begin, end = self.start(first, last, from_us), self.start(first, last, before_us)
        gone = self.gone[self.gone_us < at_us]
        return end - begin - (np.searchsorted(gone, end) - np.searchsorted(gone, begin))


@dataclass(frozen=True, slots=True)
class Found:
    """The reactions to some posts, or to all posts of some authors, for counting them in several windows."""

    size: int
    stretches: Sequence[tuple[Part, I64, I64, I64]]

    def count(self, from_us: int, before_us: int, at_us: int) -> Floats:
        """Count for each post or author what came in [from_us, before_us) and still stood at ``at_us``."""
        total = np.zeros(self.size)
        for part, which, first, last in self.stretches:
            if part.begin_us < before_us and part.begin_us + HOUR_US > from_us:
                total += np.bincount(which, part.count(first, last, from_us, before_us, at_us), self.size)
        return total

    def last_us(self, before_us: int) -> Floats:
        """Return when the last one came, even if it was undone later. NaN stands for none."""
        found = np.full(self.size, np.nan)
        for part, which, first, last in self.stretches:
            end = part.start(first, last, before_us)
            some = end > first
            np.fmax.at(found, which[some], part.since_us(end[some] - 1))
        return found


class Reactions:
    """All likes or all reposts of the last day."""

    def __init__(self) -> None:
        self.parts: list[Part] = []
        # A second like of a reader for the same post counts as one with the first. It ends when both are
        # undone. For such readers and posts, this has the records that still stand.
        self.several: dict[Pair, set[int]] = {}

    def take(self, begin_us: int, new: Reacted, undone: Ends, left: Ends) -> None:
        """Take in what happened within an hour, all of it later than what is known."""
        until_us = np.minimum(undone.next(new.record, new.since_us), left.next(new.reader, new.since_us))
        part = Part.build(begin_us, replace(new, until_us=until_us))
        if pairs := self._liked_again(part, undone, left):
            again, settled = self._one_by_one(pairs, new, undone, left)
            part = Part.build(begin_us, Reacted.joined([part.rows().take(~_among(part, pairs)), again]))
            undone = undone.take(~settled)
        for old in self.parts:
            which, rows = old.of_readers(undone.account)
            some = old.record[rows] == undone.number[which].astype(np.uint32)
            whose, theirs = old.of_readers(left.account)
            old.end(
                np.append(rows[some], theirs), np.append(undone.time_us[which[some]], left.time_us[whose])
            )
        self.parts = added(self.parts, part)

    def to_posts(self, posts: U64) -> Found:
        return Found(len(posts), [(part, *part.of_posts(posts)) for part in self.parts])

    def to_authors(self, authors: U64) -> Found:
        return Found(len(authors), [(part, *part.of_authors(authors)) for part in self.parts])

    def given_by(self, reader: int) -> Reacted:
        """Return everything that one reader reacted to, in no order."""
        found = []
        for part in self.parts:
            _, rows = part.of_readers(np.array([reader], np.uint64))
            post = part.place_of_post(rows)
            until_us, undone = np.full(len(rows), NEVER), part.ended[rows]
            until_us[undone] = part.gone_us[np.searchsorted(part.gone, rows[undone])]
            found.append(
                Reacted(
                    since_us=part.since_us(rows),
                    until_us=until_us,
                    reader=np.full(len(rows), reader, np.uint64),
                    post=part.posts[post],
                    author=part.authors[part.author[post]],
                    record=part.record[rows].astype(np.uint64),
                )
            )
        return Reacted.joined(found or [Reacted.none()])

    def forget(self, before_us: int) -> None:
        """Drop the hours that began before a moment."""
        if self.parts and self.parts[0].begin_us < before_us:
            self.parts = [part for part in self.parts if part.begin_us >= before_us]
            self.several = {pair: each for pair, each in self.several.items() if self._standing(*pair)}

    def _liked_again(self, part: Part, undone: Ends, left: Ends) -> set[Pair]:
        """Return the readers and posts with more than one like, and those where one of several may end.

        ``part`` has the new likes.
        """
        post = np.repeat(np.arange(len(part.posts)), np.diff(part.post_rows))
        both = np.sort(post << 32 | part.reader)
        twice = both[1:][both[1:] == both[:-1]].tolist()
        found = {(int(part.readers[each & HALF]), int(part.posts[each >> 32])) for each in twice}
        for old in self.parts:
            row = _known_already(old, part, post)
            who, what = part.readers[part.reader[row]].tolist(), part.posts[post[row]].tolist()
            found |= set(zip(who, what, strict=True))
        if self.several:
            busy = set(undone.account.tolist()) | set(left.account.tolist())
            found |= {pair for pair in self.several if pair[0] in busy}
        return found

    def _one_by_one(self, pairs: set[Pair], new: Reacted, undone: Ends, left: Ends) -> tuple[Reacted, Bools]:
        """Go through what happened to some readers and posts, event by event.

        Ends the rows that are known already. Returns the new ones, and which undone likes are settled.
        """
        posts_of: dict[int, set[int]] = defaultdict(set)
        for reader, post in pairs:
            posts_of[reader].add(post)
        readers = np.array(sorted(posts_of), np.uint64)
        # Time, kind, reader and row. At equal times, a like comes before its end.
        kinds = ((new.since_us, new.reader), (undone.time_us, undone.account), (left.time_us, left.account))
        events = [
            (int(times[row]), kind, int(accounts[row]), row)
            for kind, (times, accounts) in enumerate(kinds)
            for row in np.flatnonzero(np.isin(accounts, readers)).tolist()
        ]
        # The likes that stand: their part, or None for a new one, their row, and their records.
        standing: dict[Pair, tuple[Part | None, int, set[int]]] = {}
        for pair in pairs:
            if place := self._standing(*pair):
                part, row = place
                standing[pair] = part, row, self.several.pop(pair, {int(part.record[row])})
        until_us: dict[int, int] = {}
        settled = np.zeros(len(undone.number), bool)
        for at_us, kind, reader, event in sorted(events):
            if kind == 0:
                pair = reader, int(new.post[event])
                if pair in pairs:
                    if pair not in standing:
                        until_us[event] = NEVER
                        standing[pair] = None, event, set()
                    standing[pair][2].add(int(new.record[event]) & HALF)
                continue
            for pair in [(reader, post) for post in posts_of[reader] if (reader, post) in standing]:
                known, row, records = standing[pair]
                if kind == 1:
                    record = int(undone.number[event]) & HALF
                    settled[event] |= record in records
                    records.discard(record)
                if kind == 2 or not records:
                    del standing[pair]
                    if known is None:
                        until_us[row] = at_us
                    else:
                        known.end(np.array([row]), np.array([at_us]))
        for pair, (known, row, records) in standing.items():
            own = new.record[row] if known is None else known.record[row]
            if records != {int(own) & HALF}:
                self.several[pair] = records
        again = new.take(np.array(list(until_us), np.int64))
        return replace(again, until_us=np.array(list(until_us.values()), np.int64)), settled

    def _standing(self, reader: int, post: int) -> tuple[Part, int] | None:
        """Find the row that says that a reader likes a post."""
        for part in self.parts:
            rows = part.of_pair(reader, post)
            rows = rows[~part.ended[rows]]
            if len(rows):
                return part, int(rows[0])
        return None


def _known_already(old: Part, new: Part, post: I64) -> I64:
    """Return the rows of a new part whose reader likes the same post already, by a like in an old part.

    ``post`` has the place of the post of each new row.
    """
    of_post, of_reader = find(old.posts, new.posts)[post], find(old.readers, new.readers)[new.reader]
    some = np.flatnonzero((of_post >= 0) & (of_reader >= 0))
    of_post, of_reader = of_post[some], of_reader[some]
    which, entries = spread(*stretches(old.reader_rows, of_reader))
    rows = old.by_reader[entries]
    first, last = stretches(old.post_rows, of_post[which])
    return some[which[(rows >= first) & (rows < last) & ~old.ended[rows]]]


def _among(part: Part, pairs: Iterable[Pair]) -> Bools:
    """Say which rows are likes of some readers for some posts."""
    found = np.zeros(len(part), bool)
    for reader, post in pairs:
        found[part.of_pair(reader, post)] = True
    return found
