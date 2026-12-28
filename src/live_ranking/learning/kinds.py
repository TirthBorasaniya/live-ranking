"""Kinds of models that compete with each other, and the settings that each of them may choose from."""

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

import pyarrow as pa

from live_ranking.learning.facts import Floats


class Model(Protocol):
    def predict(self, table: pa.Table) -> Floats: ...


@dataclass(frozen=True, slots=True)
class Kind:
    """One kind of model with the settings that it may choose from."""

    name: str
    learn: Callable[[pa.Table, Floats, Floats, Any], Model]
    settings: tuple[Any, ...]


def learn(
    rows: tuple[pa.Table, Floats, Floats], wanted: Mapping[str, tuple[Kind, Any]], *, at_once: int = 3
) -> dict[str, Model]:
    """Let several models learn from the same rows: what is known, what happened, and the weights."""
    with ThreadPoolExecutor(at_once) as pool:
        models = pool.map(lambda each: each[0].learn(*rows, each[1]), wanted.values())
        return dict(zip(wanted, models, strict=True))
