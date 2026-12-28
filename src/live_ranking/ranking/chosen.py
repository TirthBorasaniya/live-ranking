"""The settings that the settings day chose. docs/ranker-protocol.md says how."""

from typing import Final

from live_ranking.learning import trees
from live_ranking.ranking.methods import KnownAuthors, SharedLikes
from live_ranking.ranking.ranker import NUMBERS
from live_ranking.ranking.towers import Settings

KNOWN_AUTHORS: Final = KnownAuthors(loyal=0.5, fame=0.25, half_life_h=2)
SHARED_LIKES: Final = SharedLikes(likes=200, rare=0.5, busy=0.5, people=1000, half_life_h=1)
TOWERS: Final = Settings(speed=0.01, passes=16, width=128, likes=100)
RANKER: Final = "boosted trees"
RANKER_SETTINGS: Final = trees.Settings((), NUMBERS, leaves=63, rounds=400)
