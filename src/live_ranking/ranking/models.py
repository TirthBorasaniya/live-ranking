"""The kinds of models that the ranker may use, from the simplest to the most complex."""

from itertools import product
from typing import Final

from live_ranking.learning import logistic, network, trees
from live_ranking.learning.kinds import Kind
from live_ranking.ranking.ranker import FACTS, NUMBERS

# What a logistic regression cannot find out by itself: whether two numbers say more together.
PAIRS: Final = (
    "shared_score_step*age_step", "shared_place_step*authors_place_step", "towers_score_step*age_step",
    "post_likes_1h_step*age_step", "reader_author_likes_24h_step*age_step",
)  # fmt: skip
KINDS: Final = (
    Kind(
        "logistic regression",
        logistic.fit,
        tuple(
            logistic.Settings(facts, shrinkage)
            for facts, shrinkage in product((FACTS, FACTS + PAIRS), (2, 8))
        ),
    ),
    Kind(
        "boosted trees",
        trees.fit,
        tuple(
            trees.Settings((), NUMBERS, leaves, rounds) for leaves, rounds in product((15, 63), (200, 400))
        ),
    ),
    Kind(
        "neural network",
        network.fit,
        tuple(
            network.Settings(FACTS, 8, pairs, layers, 5, 5, 3, 0.002)
            for pairs, layers in ((True, ()), (False, (32,)))
        ),
    ),
)
