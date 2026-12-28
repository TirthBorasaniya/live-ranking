"""The settings that the settings day chose. docs/ranker-protocol.md says how."""

from collections.abc import Mapping
from typing import Final

from live_ranking.learning import trees
from live_ranking.ranking.methods import POPULAR, KnownAuthors, Method, SharedLikes
from live_ranking.ranking.ranker import AUTHORS, SHARED, numbers_from
from live_ranking.ranking.towers import Settings

KNOWN_AUTHORS: Final = KnownAuthors(loyal=0.5, fame=0.25, half_life_h=2)
SHARED_LIKES: Final = SharedLikes(likes=200, rare=0.5, busy=0.5, people=1000, half_life_h=1)
TOWERS: Final = Settings(speed=0.01, passes=16, width=128, likes=100)
# The ranker orders the posts of these methods and the popular ones. It does without the two towers.
SOURCES: Final[Mapping[str, Method]] = {SHARED: SHARED_LIKES, AUTHORS: KNOWN_AUTHORS}
RANKER: Final = "boosted trees"
RANKER_SETTINGS: Final = trees.Settings((), numbers_from([POPULAR, *SOURCES]), leaves=63, rounds=400)
