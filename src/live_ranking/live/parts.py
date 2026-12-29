"""How the live state is divided: one sorted part for each hour, and two for the current one.

A part is never sorted again after its hour is over, and old hours are dropped as a whole. New rows go into a
small second part, which is quick to sort. When it has grown to SMALL, it is merged into the part of the hour.
"""

from collections.abc import Sequence
from typing import Final, Protocol, Self

SMALL: Final = 50_000


class Sorted(Protocol):
    """Rows of one hour, or of a piece of it, sorted by what they are looked up by."""

    begin_us: int

    def __len__(self) -> int: ...

    @classmethod
    def merged(cls, parts: Sequence[Self]) -> Self: ...


def added[P: Sorted](parts: list[P], new: P) -> list[P]:
    """Return the parts with new rows, which belong to the hour of the last part or to a later one."""
    if not len(new):
        return parts
    earlier = [part for part in parts if part.begin_us != new.begin_us]
    current = [part for part in parts if part.begin_us == new.begin_us]
    if len(earlier) > 1 and earlier[-2].begin_us == earlier[-1].begin_us:
        # Their hour is over.
        earlier[-2:] = [type(new).merged(earlier[-2:])]
    if len(current) == 2 and len(current[1]) + len(new) <= SMALL:
        current[1] = type(new).merged([current[1], new])
    elif len(current) == 2 or len(new) > SMALL:
        current = [type(new).merged([*current, new])] if current else [new]
    else:
        current.append(new)
    return earlier + current
