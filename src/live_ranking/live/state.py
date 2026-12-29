"""The likes, reposts and posts of the last day, in memory."""

from dataclasses import replace
from threading import Lock
from typing import Final

from live_ranking.live.hourly import Hourly
from live_ranking.live.news import Languages, News
from live_ranking.live.posts import Posts
from live_ranking.live.reactions import Reactions
from live_ranking.ranking.events import REACTIONS
from live_ranking.ranking.methods import LENGTH, SPARE
from live_ranking.ranking.protocol import HOUR_US, LOOK_BACK_US, STORED_AFTER_US

# Whole hours that are kept next to the current one. A request uses the values of an hour that ended up to 70
# minutes ago, and these cover the day before that hour.
HOURS: Final = LOOK_BACK_US // HOUR_US + 1


class State:
    """Everything of the last day that the ranking reads. It knows what happened before ``known_us``.

    One thread takes the news in, and holds ``lock`` while it changes something. Others hold it to read. An
    empty state can begin at any ``known_us``.
    """

    def __init__(self, *, hours: int = HOURS, known_us: int = 0) -> None:
        self.lock = Lock()
        self.known_us = known_us
        self.languages = Languages()
        self.posts = Posts()
        self.likes = Reactions()
        self.reposts = Reactions()
        self._kept_us = hours * HOUR_US
        self._hourly: dict[int, Hourly] = {}

    def take(self, news: News) -> None:
        """Take in what happened next."""
        if not self.known_us <= news.from_us <= news.before_us:
            raise ValueError("this is older than what is known already")
        with self.lock:
            self._take(news)

    def _take(self, news: News) -> None:
        languages = self.languages.numbers(news.languages)[news.posts.languages]
        news = replace(news, posts=replace(news.posts, languages=languages), languages=self.languages.known)
        kinds = dict(zip(REACTIONS.values(), (self.likes, self.reposts), strict=True))
        for begin_us in range(news.from_us // HOUR_US * HOUR_US, news.before_us, HOUR_US):
            of_hour = news.between(begin_us, begin_us + HOUR_US)
            self.posts.take(begin_us, of_hour.posts, of_hour.deleted["post"], of_hour.left)
            for kind, reactions in kinds.items():
                reactions.take(begin_us, of_hour.reactions[kind], of_hour.deleted[kind], of_hour.left)
        self.known_us = news.before_us
        oldest_us = self.known_us // HOUR_US * HOUR_US - self._kept_us
        self.posts.forget(oldest_us)
        for reactions in kinds.values():
            reactions.forget(oldest_us)

    def hourly(self, hour_us: int) -> Hourly:
        """Return what was known at the end of an hour. It is worked out when it is first asked for."""
        known = self._hourly
        if hour_us not in known:
            if hour_us > self.known_us:
                raise ValueError("this hour is not over yet")
            found = Hourly.of(self.posts, self.likes, self.languages, hour_us, LENGTH + SPARE)
            # Requests use the hour before for some minutes more.
            known = {hour: each for hour, each in known.items() if hour == hour_us - HOUR_US}
            self._hourly = known = known | {hour_us: found}
        return known[hour_us]

    def prepare(self) -> None:
        """Work out the hourly values that requests need now, and those that they need some minutes later.

        That takes some seconds. The thread that takes the news in can do it without the lock.
        """
        for at_us in (self.known_us - STORED_AFTER_US, self.known_us):
            self.hourly(at_us // HOUR_US * HOUR_US)
