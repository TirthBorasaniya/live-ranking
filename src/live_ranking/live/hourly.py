"""What the ranking needs only once an hour: the popular posts, and how many likes everyone gave."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Self

import numpy as np

from live_ranking.feed.popular import HALF_LIFE, MIN_LIKERS
from live_ranking.live.arrays import U64, Floats, add_up, best, find
from live_ranking.live.news import Languages
from live_ranking.live.posts import Posts
from live_ranking.live.reactions import Reactions
from live_ranking.ranking.protocol import LOOK_BACK_US

# Stands for posts in all languages.
ALL: Final = "*"
_HALF_LIFE_US: Final = HALF_LIFE.total_seconds() * 1e6


@dataclass(frozen=True, slots=True)
class Hourly:
    """What was known at the end of an hour about the day before it.

    ``popular`` has the best posts of each language, and of ALL, with their scores. ``given`` says how many
    likes each of ``readers`` gave.
    """

    hour_us: int
    popular: Mapping[str, tuple[U64, Floats]]
    readers: U64
    given: Floats

    @classmethod
    def of(cls, posts: Posts, likes: Reactions, languages: Languages, hour_us: int, length: int) -> Self:
        """Add up the day before the end of an hour. ``length`` is the number of posts for each language."""
        since_us = hour_us - LOOK_BACK_US
        day = [part for part in likes.parts if since_us <= part.begin_us < hour_us]
        readers, given = [np.empty(0, np.uint64)], [np.empty(0)]
        for part in day:
            undone = part.reader[part.gone[part.gone_us < hour_us]]
            readers.append(part.readers)
            given.append(np.diff(part.reader_rows) - np.bincount(undone, minlength=len(part.readers)))
        everyone, likes_given = add_up(np.concatenate(readers), np.concatenate(given))

        numbers, sets = [np.empty(0, np.uint64)], [np.empty(0, np.uint32)]
        for written in posts.parts:
            if since_us <= written.begin_us < hour_us:
                offered = ~written.hidden & (written.until_us >= hour_us)
                numbers.append(written.posts[offered])
                sets.append(written.languages[offered])
        order = np.argsort(number := np.concatenate(numbers))
        number, of_set = number[order], np.concatenate(sets)[order]
        likers, score = np.zeros(len(number)), np.zeros(len(number))
        for part in day:
            stands = part.stands(rows := np.arange(len(part)), hour_us).astype(np.float64)
            fading = stands * 0.5 ** ((hour_us - part.since_us(rows)) / _HALF_LIFE_US)
            place = find(number, part.posts)
            some = place >= 0
            likers[place[some]] += np.add.reduceat(stands, part.post_rows[:-1])[some]
            score[place[some]] += np.add.reduceat(fading, part.post_rows[:-1])[some]
        enough = likers >= MIN_LIKERS
        number, score, of_set = number[enough], score[enough], of_set[enough]
        sets_of: dict[str, list[int]] = defaultdict(list)
        for each in np.unique(of_set).tolist():
            for language in languages.known[each].split(","):
                sets_of[language].append(each)
        popular = {}
        for language, some_sets in {**sets_of, ALL: None}.items():
            rows = np.arange(len(number)) if some_sets is None else np.flatnonzero(np.isin(of_set, some_sets))
            rows = rows[best(score[rows], number[rows], length)]
            popular[language] = number[rows], score[rows]
        return cls(hour_us, popular, everyone, likes_given)

    def given_by(self, readers: U64) -> Floats:
        """Return how many likes some readers gave, and 1 for those who gave none."""
        found, place = np.ones(len(readers)), find(self.readers, readers)
        found[place >= 0] = np.maximum(self.given[place[place >= 0]], 1)
        return found
