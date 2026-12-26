"""Made-up auctions of a campaign."""

import numpy as np

from ad_bidding.dataset import AHEAD_US
from ad_bidding.replay import DAY_US, Day

HOUR_US = 3_600_000_000


def day(number: int, count: int = 3000, error: float = 2.0, power: float = 0.0) -> Day:
    """Ads of one day, with a quiet night.

    ``error`` times as many clicks happen as the model predicts, times what the price says: (price / 100) to
    the power of ``power``.
    """
    random = np.random.default_rng(number)
    start_us = (20_000 + number) * DAY_US - AHEAD_US
    time_us = start_us + np.sort(random.choice(DAY_US // 1000, count, replace=False)) * 1000
    time_us = time_us[(time_us < start_us + 2 * HOUR_US) | (time_us > start_us + 5 * HOUR_US)]
    log_odds = random.normal(-3.5, 0.8, len(time_us)).astype(np.float64)
    price = random.integers(0, 300, len(time_us)).astype(np.float64)
    chance = error * (np.maximum(price, 1) / 100) ** power / (1 + np.exp(-log_odds))
    happened = (random.random(len(time_us)) < chance).astype(np.float64)
    in_time = happened * (random.random(len(time_us)) < 0.9)
    return Day(start_us, time_us, price, log_odds, happened, in_time)
