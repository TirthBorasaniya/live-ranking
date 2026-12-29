"""Computes the shared features from events in memory, by the same definition file as SQL and Flink."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from live_ranking.features.definitions import Definitions, Feature
from live_ranking.live.arrays import I64, Floats


class Events(Protocol):
    """Events of one kind for a number of keys."""

    @property
    def size(self) -> int: ...

    def count(self, from_us: int, before_us: int, at_us: int) -> Floats:
        """Count for each key the events in [from_us, before_us) that had not been undone at ``at_us``."""

    def last_us(self, before_us: int) -> Floats:
        """Return for each key when the last event came, even if it was undone later. NaN stands for none."""


@dataclass(frozen=True, slots=True)
class Few:
    """Some events, in any order. ``which`` has the number of the key of each."""

    size: int
    which: I64
    since_us: I64
    until_us: I64

    def count(self, from_us: int, before_us: int, at_us: int) -> Floats:
        some = (self.since_us >= from_us) & (self.since_us < before_us) & (self.until_us >= at_us)
        return np.bincount(self.which[some], minlength=self.size).astype(np.float64)

    def last_us(self, before_us: int) -> Floats:
        found, some = np.full(self.size, np.nan), self.since_us < before_us
        np.fmax.at(found, self.which[some], self.since_us[some])
        return found


def compute(
    definitions: Definitions, events: Mapping[tuple[str, tuple[str, ...]], tuple[Events, I64]], at_us: int
) -> dict[str, Floats]:
    """Return a column for each feature, as of a moment.

    ``events`` has the events of each kind for its keys, and the number of the key for each row of the result.
    """
    found = {}
    for feature in definitions.features:
        some, key = events[feature.event, feature.per]
        found[feature.name] = _value(feature, some, at_us)[key]
    return found


def _value(feature: Feature, events: Events, at_us: int) -> Floats:
    step_us, now = feature.step_us, at_us // feature.step_us
    from_us = (now - feature.steps) * step_us
    if feature.combine == "count":
        return events.count(from_us, at_us, at_us)
    if feature.combine == "fading":
        total = np.zeros(events.size)
        for age, weight in enumerate(feature.weights):
            begin_us = (now - age) * step_us
            total += weight * events.count(begin_us, min(begin_us + step_us, at_us), at_us)
        return total
    if feature.combine == "since":
        last_us = events.last_us(at_us)
        return np.where(last_us >= from_us, (at_us - last_us) / 1e6, np.nan)
    raise NotImplementedError(f"{feature.name}: the live state has no values to add up")
