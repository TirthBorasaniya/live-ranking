"""Facts are columns of text. Models work with a number for each value."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
from numpy.typing import NDArray

Floats = NDArray[np.float64]
# Stands between the two values of a pair. No fact contains it.
JOINT: Final = "\x1f"


def column(table: pa.Table, fact: str) -> pa.Array:
    """Return the values of a fact, or of a pair of facts such as "system*format".

    A missing value is a value of its own, the empty text.
    """
    parts = [pc.fill_null(table[name], "") for name in fact.split("*")]
    joined = parts[0] if len(parts) == 1 else pc.binary_join_element_wise(*parts, JOINT)
    return joined.combine_chunks().cast(pa.string())


def value(row: Mapping[str, str | None], fact: str) -> str:
    """Return the value that ``column`` would have for a single row."""
    return JOINT.join(row[name] or "" for name in fact.split("*"))


@dataclass(frozen=True, slots=True)
class Vocabulary:
    """The values of each fact that were seen often enough to learn from. All others share the number 0."""

    known: Mapping[str, tuple[str, ...]]

    @classmethod
    def learn(cls, table: pa.Table, facts: Sequence[str], weight: Floats, rare: float) -> "Vocabulary":
        """Keep the values whose rows have a total weight of at least ``rare``."""
        known = {}
        for fact in facts:
            coded = column(table, fact).dictionary_encode()
            seen = np.bincount(coded.indices.to_numpy(), weights=weight, minlength=len(coded.dictionary))
            known[fact] = tuple(coded.dictionary.filter(pa.array(seen >= rare)).to_pylist())
        return cls(known)

    @property
    def sizes(self) -> list[int]:
        """How many numbers each fact has, with the 0."""
        return [len(values) + 1 for values in self.known.values()]

    def numbers(self, table: pa.Table) -> NDArray[np.int32]:
        """Return one row per row of the table and one column per fact."""
        found: list[Any] = [
            pc.fill_null(pc.index_in(column(table, fact), pa.array(values, pa.string())), -1).to_numpy() + 1
            for fact, values in self.known.items()
        ]
        return np.column_stack(found or [np.empty((table.num_rows, 0))]).astype(np.int32)
