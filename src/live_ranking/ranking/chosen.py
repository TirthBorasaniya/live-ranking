"""The settings that the settings day chose. docs/ranker-protocol.md says how."""

from typing import Final

from live_ranking.learning import logistic
from live_ranking.ranking.methods import KnownAuthors, SharedLikes
from live_ranking.ranking.ranker import FACTS
from live_ranking.ranking.towers import Settings

SHARED_LIKES: Final = SharedLikes()
KNOWN_AUTHORS: Final = KnownAuthors()
TOWERS: Final = Settings()
RANKER: Final = "logistic regression"
RANKER_SETTINGS: Final = logistic.Settings(FACTS, 2)
