"""The rules for cases and lists, written down one event at a time, to compare the queries with."""

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from live_ranking.events import LIKE, POST, Event
from live_ranking.feed.popular import HALF_LIFE, MIN_LIKERS, UNSAFE
from live_ranking.ranking.methods import KnownAuthors, SharedLikes
from tests.helpers import number

HOUR = 3_600_000_000
DAY = 24 * HOUR


@dataclass
class Post:
    author: str
    seen_us: int
    languages: set[str]
    hidden: bool


@dataclass
class Known:
    """Everything that is known just before a moment, from the events until then."""

    posts: dict[str, Post] = field(default_factory=dict)
    gone: set[str] = field(default_factory=set)
    # Since when each reader has liked each post. The keys of the likes that still stand say how long.
    likes: dict[str, dict[str, int]] = field(default_factory=lambda: defaultdict(dict))
    keys: dict[tuple[str, str], set[str]] = field(default_factory=lambda: defaultdict(set))
    targets: dict[tuple[str, str], str] = field(default_factory=dict)

    def __init__(self, events: Iterable[Event], before_us: float = math.inf) -> None:
        self.posts, self.gone, self.likes = {}, set(), defaultdict(dict)
        self.keys, self.targets = defaultdict(set), {}
        for event in events:
            if event.seen_us < before_us:
                self._apply(event)

    def _apply(self, event: Event) -> None:
        name, record = f"{event.did}/{event.rkey}", event.record or {}
        if event.kind == "account" and not event.active:
            self.gone |= {name for name, post in self.posts.items() if post.author == event.did}
            for post in list(self.likes[event.did]):
                self.keys.pop((event.did, post))
            self.likes[event.did].clear()
        elif event.kind == "delete" and event.collection == POST:
            # A post that arrives later is a new one.
            self.gone |= {name} & self.posts.keys()
        elif event.kind == "delete" and event.collection == LIKE:
            post = self.targets.get((event.did, event.rkey), "")
            self.keys[event.did, post].discard(event.rkey)
            if not self.keys[event.did, post]:
                self.likes[event.did].pop(post, None)
        elif event.collection == POST and name not in self.posts:
            languages = {code.lower().split("-")[0] for code in record["langs"]} or {""}
            labels = {label["val"] for label in record.get("labels", {}).get("values", [])}
            hidden = "reply" in record or bool(labels & set(UNSAFE))
            self.posts[name] = Post(event.did, event.seen_us, languages, hidden)
        elif event.collection == LIKE:
            author, _, key = record["subject"]["uri"].removeprefix("at://").split("/")
            if author != event.did:
                post = f"{author}/{key}"
                self.targets[event.did, event.rkey] = post
                self.keys[event.did, post].add(event.rkey)
                self.likes[event.did].setdefault(post, event.seen_us)

    def recent_likes(self, reader: str, since_us: float) -> dict[str, int]:
        return {post: at for post, at in self.likes[reader].items() if at >= since_us}

    def likers(self, post: str, since_us: float) -> dict[str, int]:
        return {reader: at for reader, own in self.likes.items() if (at := own.get(post, -1)) >= since_us}


@dataclass
class Case:
    reader: str
    time_us: int
    known: Known
    likes: dict[str, int]
    languages: set[str]
    answers: set[str]

    def offers(self, name: str) -> bool:
        post = self.known.posts.get(name)
        return (
            post is not None
            and name not in self.known.gone
            and post.seen_us >= self.time_us - DAY
            and not post.hidden
            and post.author != self.reader
            and name not in self.likes
            and (not self.languages or bool(post.languages & self.languages))
        )


def cases(events: list[Event], day_us: int) -> list[Case]:
    """Return the cases of a day in order, with those that have no right answer."""
    end, found = Known(events), []
    for reader in list(end.likes):
        hours: dict[int, list[int]] = defaultdict(list)
        for at in end.likes[reader].values():
            hours[(at - day_us) // HOUR].append(at)
        for hour, times in hours.items():
            if 1 <= hour <= 22:
                found.append(_case(events, end, reader, min(times)))
    return sorted(found, key=lambda case: (case.time_us, number(case.reader)))


def _case(events: list[Event], end: Known, reader: str, time_us: int) -> Case:
    known = Known(events, time_us)
    likes = known.recent_likes(reader, time_us - DAY)
    posts = [known.posts[name] for name in likes if name in known.posts]
    languages = {code for post in posts if post.seen_us >= time_us - DAY for code in post.languages}
    case = Case(reader, time_us, known, likes, set() if languages == {""} else languages, set())
    later = [name for name, at in end.likes[reader].items() if time_us <= at < time_us + HOUR]
    case.answers = {name for name in later if case.offers(name)}
    return case


def popular(events: list[Event], case: Case, hour_us: int) -> dict[str, float]:
    """Return the score of every popular post that the case offers, as of the end of an hour."""
    known, scores, likers = Known(events, hour_us), defaultdict[str, float](float), Counter[str]()
    for reader in list(known.likes):
        for name, at in known.recent_likes(reader, hour_us - DAY).items():
            likers[name] += 1
            scores[name] += 0.5 ** ((hour_us - at) / (HALF_LIFE.total_seconds() * 1e6))
    return {
        name: score
        for name, score in scores.items()
        if likers[name] >= MIN_LIKERS
        and name in known.posts
        and name not in known.gone
        and known.posts[name].seen_us >= hour_us - DAY
        and case.offers(name)
    }


def shared_likes(
    events: list[Event], case: Case, hour_us: int, known_us: int, settings: SharedLikes
) -> dict[str, float]:
    """Return the score of every post that people with the same likes liked, if the case offers it."""
    known, hourly = Known(events, known_us), Known(events, hour_us)
    since = known_us - settings.look_back_h * HOUR
    own = known.recent_likes(case.reader, since)
    last = sorted(own, key=lambda name: (-own[name], number(name)))[: settings.likes]
    sums: dict[str, float] = defaultdict(float)
    for name in last:
        by_hour = sorted(hourly.likers(name, hour_us - settings.look_back_h * HOUR).values())
        first_us = by_hour[-settings.likers] if len(by_hour) > settings.likers else 0
        for person, at in known.likers(name, since).items():
            if person != case.reader and at >= first_us:
                sums[person] += max(len(by_hour), 1) ** -settings.rare
    weights = {
        person: weight * max(len(hourly.recent_likes(person, hour_us - DAY)), 1) ** -settings.busy
        for person, weight in sums.items()
    }
    scores: dict[str, float] = defaultdict(float)
    for person in in_order(weights)[: settings.people]:
        for name, at in known.recent_likes(person, known_us - DAY).items():
            scores[name] += weights[person] * 0.5 ** ((known_us - at) / (settings.half_life_h * HOUR))
    return {name: score for name, score in scores.items() if case.offers(name)}


def known_authors(
    events: list[Event], case: Case, hour_us: int, known_us: int, settings: KnownAuthors
) -> dict[str, float]:
    """Return the score of every post by an author whom the reader liked, if the case offers it."""
    known, hourly = Known(events, known_us), Known(events, hour_us)
    liked = Counter(name.split("/")[0] for name in known.recent_likes(case.reader, known_us - DAY))
    scores = {}
    for name, post in known.posts.items():
        if liked[post.author] and name not in known.gone and post.seen_us >= known_us - DAY:
            fame = (1 + len(hourly.likers(name, hour_us - DAY))) ** settings.fame
            fading = 0.5 ** ((known_us - post.seen_us) / (settings.half_life_h * HOUR))
            scores[name] = liked[post.author] ** settings.loyal * fame * fading
    return {name: score for name, score in scores.items() if case.offers(name)}


def in_order(scores: Mapping[str, float]) -> list[str]:
    return sorted(scores, key=lambda name: (-np.float32(scores[name]), number(name)))


def filled_up(first: list[str], more: list[str]) -> list[Any]:
    return first + [name for name in more if name not in first]
