"""What is fixed before the test days are opened. docs/ads-protocol.md explains it.

The settings are those that ``compare`` chose on earlier days. Nothing here may change once a test day was
read.
"""

from collections.abc import Mapping
from typing import Any, Final

from ad_bidding import clicks
from ad_bidding.bids import PriceEvidence
from live_ranking.learning import logistic, network, trees
from live_ranking.learning.calibration import Rule

_PLACE: Final = (
    "campaign", "exchange", "size", "visibility", "format", "site", "slot", "system", "browser",
)  # fmt: skip

CLICK_MODEL: Final = "logistic regression"
# The test reports all of them, but only the click model is used for bids.
MODELS: Final[Mapping[str, Any]] = {
    "campaign average": logistic.Settings(("campaign",), shrinkage=0, free=("campaign",)),
    "logistic regression": logistic.Settings(
        (*_PLACE, "system*format", "browser*exchange", "floor", "size*visibility"),
        shrinkage=2,
        free=("campaign",),
    ),
    "boosted trees": trees.Settings(
        ("campaign", "exchange", "size", "visibility", "format", "system", "browser"),
        tuple(clicks.NUMBERS),
        leaves=7,
        rounds=200,
    ),
    "neural network": network.Settings(
        _PLACE,
        width=8,
        pairs=True,
        layers=(),
        shrinkage=2,
        vector_shrinkage=5,
        passes=5,
        speed=0.005,
    ),
}
LEVEL: Final = Rule(
    prior=20, half_life_us=12 * 3_600_000_000, delay_us=2 * 3_600_000_000, step_us=10 * 60_000_000
)

STRATEGY: Final = "paced bid"
# Strength and limit.
PACE: Final = (2.0, 4.0)
# The model is right for ads that cost 104.
PRICE_EVIDENCE: Final = PriceEvidence(power=0.225, scale=104**-0.225)
