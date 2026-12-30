"""Finds and orders posts for one reader at the moment of a request.

It follows the queries in ``ranking.methods`` and ``ranking.ranker`` step by step, for one case instead of
thousands. The settings are the same objects.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import Final

import numpy as np
import pyarrow as pa

from live_ranking.learning.kinds import Model
from live_ranking.live import counters
from live_ranking.live.arrays import I64, U64, Bools, Floats, add_up, best, spread
from live_ranking.live.hourly import ALL, Hourly
from live_ranking.live.news import Reacted
from live_ranking.live.posts import About
from live_ranking.live.reactions import Found
from live_ranking.live.state import State
from live_ranking.ranking import chosen
from live_ranking.ranking.events import COUNTERS, NEVER
from live_ranking.ranking.methods import POPULAR, KnownAuthors, SharedLikes
from live_ranking.ranking.protocol import HOUR_US, LOOK_BACK_US, STORED_AFTER_US
from live_ranking.ranking.ranker import AUTHORS, EACH, SHARED

# How many posts of a method are looked at first, for each that is wanted. Not all of them can be offered.
_AT_FIRST: Final = 4

type Listed = tuple[U64, Floats]


@dataclass(frozen=True, slots=True)
class Answer:
    """The posts for a reader, best first, with their scores and what the model knew about each."""

    posts: U64
    scores: Floats
    known: pa.Table


@dataclass(frozen=True, slots=True)
class _Case:
    """A reader at a moment. ``languages`` are those of the posts that the reader liked, if any."""

    reader: np.uint64
    now_us: int
    liked: U64
    languages: frozenset[str]
    fitting: Bools

    def offers(self, posts: U64, about: About) -> Bools:
        """Say which posts may be shown."""
        found: Bools = (
            ~about.hidden
            & (about.since_us >= self.now_us - LOOK_BACK_US)
            & (about.since_us < self.now_us)
            & (about.until_us >= self.now_us)
            & (about.author != self.reader)
            & self.fitting[about.languages]
            & ~np.isin(posts, self.liked)
        )
        return found


class LiveRanker:
    """Answers with the candidates of three methods, in the order of a model."""

    def __init__(
        self,
        state: State,
        model: Model | None = None,
        *,
        shared: SharedLikes = chosen.SHARED_LIKES,
        authors: KnownAuthors = chosen.KNOWN_AUTHORS,
        each: int = EACH,
    ) -> None:
        self.state = state
        self.model = model
        self.shared = shared
        self.authors = authors
        self.each = each

    def likes(self, reader: int, now_us: int) -> int:
        """Count the posts that a reader likes, from the day before a moment."""
        return len(_liked(self.state.likes.given_by(reader), now_us))

    def popular(self, reader: int, languages: Collection[str], now_us: int) -> U64:
        """Return the popular posts in some languages that fit a reader, best first."""
        case = self._case(reader, now_us, self.state.likes.given_by(reader))
        wanted = frozenset(languages)
        case = replace(case, languages=wanted, fitting=self.state.languages.with_any(wanted))
        return self._first(case, *_popular(case, self._stored(now_us)))[0]

    def fits(self, reader: int, posts: U64, now_us: int) -> Bools:
        """Say which of some posts could be shown to a reader, in any language.

        They must not be gone or older than a day, not be the reader's own, and not be liked already.
        """
        case = self._case(reader, now_us, self.state.likes.given_by(reader))
        any_language = np.full(len(self.state.languages.known), True)
        return replace(case, fitting=any_language).offers(posts, self.state.posts.about(posts))

    def rank(self, reader: int, now_us: int, known_us: int) -> Answer:
        """Return the posts for a reader at a moment, from what happened before ``known_us``."""
        if self.model is None:
            raise ValueError("without a model, candidates have no order")
        return in_order(self.model, *self.find(reader, now_us, known_us))

    def find(self, reader: int, now_us: int, known_us: int) -> tuple[U64, pa.Table]:
        """Return the candidates for a reader in the order of their numbers, and what is known about them.

        The methods and counters use what happened before ``known_us``. What the reader has liked already, and
        which posts are gone, counts until ``now_us``.
        """
        hourly = self._stored(now_us)
        own = self.state.likes.given_by(reader)
        case = self._case(reader, now_us, own)
        before = own.take(_in_the_day_before(own, known_us) & (own.until_us >= known_us))
        lists = {
            POPULAR: self._first(case, *_popular(case, hourly)),
            SHARED: self._first(case, *self._shared_likes(case, own, hourly, known_us)),
            AUTHORS: self._first(case, *self._known_authors(before, hourly, known_us)),
        }
        posts = np.unique(np.concatenate([listed for listed, _ in lists.values()]))
        numbers = self._numbers(case, posts, lists, own, known_us)
        return posts, pa.table({name: values.astype(np.float32) for name, values in numbers.items()})

    def _stored(self, now_us: int) -> Hourly:
        """Return what an hourly job would have stored by now."""
        return self.state.hourly((now_us - STORED_AFTER_US) // HOUR_US * HOUR_US)

    def _case(self, reader: int, now_us: int, own: Reacted) -> _Case:
        liked = _liked(own, now_us)
        about = self.state.posts.about(liked)
        recent = about.known & (about.since_us >= now_us - LOOK_BACK_US) & (about.since_us < now_us)
        languages = frozenset(self.state.languages.of(about.languages[recent]))
        if languages == {""}:
            languages = frozenset()
        known = self.state.languages
        fitting = known.with_any(languages) if languages else np.full(len(known.known), True)
        return _Case(np.uint64(reader), now_us, liked, languages, fitting)

    def _first(self, case: _Case, posts: U64, scores: Floats) -> Listed:
        """Return the best posts of a method that the case offers, best first."""
        count = _AT_FIRST * self.each
        while True:
            order = best(scores, posts, count)
            offered = order[case.offers(posts[order], self.state.posts.about(posts[order]))][: self.each]
            if len(offered) == self.each or count >= len(posts):
                return posts[offered], scores[offered]
            count *= _AT_FIRST

    def _shared_likes(self, case: _Case, own: Reacted, hourly: Hourly, known_us: int) -> Listed:
        """Score posts by how people like them who liked the same posts as the reader."""
        settings, likes = self.shared, self.state.likes
        look_back_us = settings.look_back_h * HOUR_US
        own = own.take(_in_the_day_before(own, known_us, look_back_us) & (own.until_us >= known_us))
        own = own.take(np.lexsort((own.post, -own.since_us))[: settings.likes])
        liked = likes.to_posts(own.post)
        likers = liked.count(hourly.hour_us - look_back_us, hourly.hour_us, hourly.hour_us)
        from_us = np.maximum(self._last_likers(liked, likers, hourly.hour_us), known_us - look_back_us)
        weight = np.maximum(likers, 1) ** -settings.rare
        people, amounts = [np.empty(0, np.uint64)], [np.empty(0)]
        for part, which, first, last in liked.stretches:
            of, rows = spread(part.start(first, last, from_us[which]), part.start(first, last, known_us))
            stands = part.stands(rows, known_us)
            people.append(part.readers[part.reader[rows[stands]]])
            amounts.append(weight[which[of[stands]]])
        person, amount = add_up(np.concatenate(people), np.concatenate(amounts))
        other = person != case.reader
        person, amount = person[other], amount[other]
        amount *= hourly.given_by(person) ** -settings.busy
        closest = best(amount, person, settings.people)
        return self._liked_by(person[closest], amount[closest], known_us)

    def _last_likers(self, liked: Found, likers: Floats, hour_us: int) -> I64:
        """Return since when likers count: for a post with many, only the last ones of the stored hours do."""
        from_us = np.zeros(liked.size, np.int64)
        for post in np.flatnonzero(likers > self.shared.likers).tolist():
            left = self.shared.likers
            for part, which, first, last in reversed(liked.stretches):
                place = np.flatnonzero(which == post)
                if part.begin_us < hour_us and len(place):
                    rows = np.arange(first[place[0]], last[place[0]])
                    rows = rows[part.stands(rows, hour_us)]
                    if len(rows) >= left:
                        from_us[post] = part.since_us(rows[-left:][:1])[0]
                        break
                    left -= len(rows)
        return from_us

    def _liked_by(self, people: U64, weights: Floats, known_us: int) -> Listed:
        """Add up the weights of the people who liked each post, less for older likes."""
        half_life_us = self.shared.half_life_h * HOUR_US
        posts, amounts = [np.empty(0, np.uint64)], [np.empty(0)]
        for part in self.state.likes.parts:
            if known_us - LOOK_BACK_US < part.begin_us + HOUR_US and part.begin_us < known_us:
                which, rows = part.of_readers(people)
                ago_us = known_us - part.since_us(rows)
                some = (ago_us > 0) & (ago_us <= LOOK_BACK_US) & part.stands(rows, known_us)
                posts.append(part.posts[part.place_of_post(rows[some])])
                amounts.append(weights[which[some]] * 0.5 ** (ago_us[some] / half_life_us))
        return add_up(np.concatenate(posts), np.concatenate(amounts))

    def _known_authors(self, own: Reacted, hourly: Hourly, known_us: int) -> Listed:
        """Score the posts of authors whom the reader liked. ``own`` has the likes that count."""
        settings, half_life_us = self.authors, self.authors.half_life_h * HOUR_US
        authors, likes = add_up(own.author, np.ones(len(own)))
        posts, scores = [np.empty(0, np.uint64)], [np.empty(0)]
        for part in self.state.posts.parts:
            which, rows = part.of_authors(authors)
            ago_us = known_us - part.since_us(rows)
            some = (ago_us > 0) & (ago_us <= LOOK_BACK_US) & ~part.hidden[rows]
            some &= part.until_us[rows] >= known_us
            posts.append(part.posts[rows[some]])
            scores.append(likes[which[some]] ** settings.loyal * 0.5 ** (ago_us[some] / half_life_us))
        found, hour_us = np.concatenate(posts), hourly.hour_us
        fame = self.state.likes.to_posts(found).count(hour_us - LOOK_BACK_US, hour_us, hour_us)
        return found, np.concatenate(scores) * (1 + fame) ** settings.fame

    def _numbers(
        self, case: _Case, posts: U64, lists: Mapping[str, Listed], own: Reacted, known_us: int
    ) -> dict[str, Floats]:
        """Return what the model knows about each candidate, by name."""
        about = self.state.posts.about(posts)
        found = self._counted(posts, about.author, own, known_us)
        found["age"] = (case.now_us - about.since_us) / HOUR_US
        for name, (listed, scores) in lists.items():
            place = np.searchsorted(posts, listed)
            found[f"{name}_place"] = np.full(len(posts), np.nan)
            found[f"{name}_place"][place] = np.arange(1, len(listed) + 1)
            if name == SHARED:
                found[f"{name}_score"] = np.full(len(posts), np.nan)
                found[f"{name}_score"][place] = scores
        return found

    def _counted(self, posts: U64, author: U64, own: Reacted, known_us: int) -> dict[str, Floats]:
        """Return the shared counters for each candidate."""
        state, each = self.state, np.arange(len(posts))
        authors, of = np.unique(author, return_inverse=True)
        written = [(part, *part.of_authors(authors)) for part in state.posts.parts]
        by_author = counters.Few(
            len(authors),
            np.concatenate([which for _, which, _ in written] or [each[:0]]),
            np.concatenate([part.since_us(rows) for part, _, rows in written] or [each[:0]]),
            np.full(sum(len(rows) for _, _, rows in written), NEVER),
        )
        place = np.searchsorted(authors, own.author)
        place[place == len(authors)] = 0
        same = authors[place] == own.author if len(authors) else np.zeros(len(own), bool)
        mine = counters.Few(1, np.zeros(len(own), np.int64), own.since_us, own.until_us)
        theirs = counters.Few(len(authors), place[same], own.since_us[same], own.until_us[same])
        return counters.compute(
            COUNTERS,
            {
                ("like", ("post",)): (state.likes.to_posts(posts), each),
                ("repost", ("post",)): (state.reposts.to_posts(posts), each),
                ("like", ("author",)): (state.likes.to_authors(authors), of),
                ("post", ("author",)): (by_author, of),
                ("like", ("reader",)): (mine, np.zeros(len(posts), np.int64)),
                ("like", ("reader", "author")): (theirs, of),
            },
            known_us,
        )


def in_order(model: Model, posts: U64, known: pa.Table) -> Answer:
    """Put candidates into the order of a model."""
    scores = model.predict(known) if len(posts) else np.empty(0)
    order = best(scores, posts, len(posts))
    return Answer(posts[order], scores[order], known.take(pa.array(order)))


def _liked(own: Reacted, now_us: int) -> U64:
    """Return the posts that a reader likes at a moment, from the day before it."""
    return own.post[_in_the_day_before(own, now_us) & (own.until_us >= now_us)]


def _in_the_day_before(rows: Reacted, at_us: int, look_back_us: int = LOOK_BACK_US) -> Bools:
    return (rows.since_us < at_us) & (rows.since_us >= at_us - look_back_us)


def _popular(case: _Case, hourly: Hourly) -> Listed:
    """Return the popular posts in the languages of the case, or in all if it has none."""
    lists = [hourly.popular[each] for each in sorted(case.languages) or [ALL] if each in hourly.popular]
    posts = np.concatenate([listed for listed, _ in lists] or [np.empty(0, np.uint64)])
    once, first = np.unique(posts, return_index=True)
    return once, np.concatenate([scores for _, scores in lists] or [np.empty(0)])[first]
