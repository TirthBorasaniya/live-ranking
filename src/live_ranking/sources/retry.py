"""Waiting times between attempts."""

import random
from typing import Final

ATTEMPTS: Final = 6
MAX_WAIT_S: Final = 60.0


def backoff(failures: int) -> float:
    """Return seconds to wait after the given number of failures in a row: 1, 2, 4 ... with jitter."""
    return min(MAX_WAIT_S, 2.0 ** (failures - 1)) * random.uniform(0.75, 1.25)  # noqa: S311
