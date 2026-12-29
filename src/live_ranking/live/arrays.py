"""Tools for sorted arrays, of which the live state consists.

Accounts, posts and records are numbers of 64 bits without a sign. They must never meet signed ones: numpy
would turn both into floating point numbers and lose digits.
"""

import numpy as np
from numpy.typing import NDArray

type U64 = NDArray[np.uint64]
type U32 = NDArray[np.uint32]
type I64 = NDArray[np.int64]
type Bools = NDArray[np.bool_]
type Floats = NDArray[np.float64]
type Names = NDArray[np.bytes_]


def find[N: (U64, I64)](ordered: N, wanted: N) -> I64:
    """Return where each wanted number first is in a sorted array, or -1."""
    if not len(ordered):
        return np.full(len(wanted), -1)
    place = np.searchsorted(ordered, wanted)
    place[place == len(ordered)] = 0
    return np.where(ordered[place] == wanted, place, -1)


def groups(ordered: U64) -> tuple[U64, I64]:
    """Return every number of a sorted array once, and where its stretch begins. The last entry is the end."""
    changes = np.flatnonzero(ordered[1:] != ordered[:-1]) + 1
    begins = np.concatenate([np.zeros(min(1, len(ordered)), np.int64), changes])
    return ordered[begins], np.append(begins, len(ordered))


def by_key(keys: U64) -> tuple[U64, U32, U32, U32]:
    """Sort rows by a key, and those with the same key in the order that they have.

    Returns every key once, where its rows begin, the numbers of the rows key by key, and for each row the
    number of its key. The second one has the end as its last entry.
    """
    rows = np.argsort(keys, kind="stable")
    once, first = groups(keys[rows])
    number = np.empty(len(keys), np.uint32)
    number[rows] = np.repeat(np.arange(len(once), dtype=np.uint32), np.diff(first))
    return once, first.astype(np.uint32), rows.astype(np.uint32), number


def stretches(begins: U32, keys: I64 | U32) -> tuple[I64, I64]:
    """Return the first row of some keys, and the row after their last one."""
    return begins[keys].astype(np.int64), begins[keys + 1].astype(np.int64)


def spread(first: I64, last: I64) -> tuple[I64, I64]:
    """Return the whole numbers of many stretches [first, last), and before them the stretch of each."""
    length = last - first
    which = np.repeat(np.arange(len(first)), length)
    return which, np.arange(len(which)) + np.repeat(first - (np.cumsum(length) - length), length)


def cut(values: U32, first: I64, last: I64, at: I64) -> I64:
    """Return where in each stretch [first, last) of ``values`` the first one is that is not below ``at``.

    The values of a stretch are in order. If all are below, the end of the stretch is returned.
    """
    low, high = first.copy(), last.copy()
    while len(open_ := np.flatnonzero(low < high)):
        middle = (low[open_] + high[open_]) // 2
        below = values[middle] < at[open_]
        low[open_[below]] = middle[below] + 1
        high[open_[~below]] = middle[~below]
    return low


def add_up(numbers: U64, amounts: Floats) -> tuple[U64, Floats]:
    """Return every number once, in order, with the sum of its amounts."""
    order = np.argsort(numbers)
    once, begins = groups(numbers[order])
    return once, np.add.reduceat(amounts[order], begins[:-1]) if len(once) else np.empty(0)


def best(scores: Floats, numbers: U64, count: int) -> I64:
    """Return where the highest scores are, best first. Equal ones are in the order of their numbers.

    Scores are compared as short numbers, as in the SQL: sums of the same amounts in another order differ in
    their last digits.
    """
    short = -scores.astype(np.float32)
    some = np.arange(len(short))
    if len(short) > 2 * count:
        some = np.flatnonzero(short <= np.partition(short, count)[count])
    return some[np.lexsort((numbers[some], short[some]))[:count]]
