"""Boosted trees. They find combinations of facts and numbers by themselves."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Self

import lightgbm as lgb
import numpy as np
import pyarrow as pa

from live_ranking.learning.facts import Floats, Vocabulary

# Events are rare, so a leaf is judged by the events that it expects, not by its rows. The same rows and
# settings always give the same trees.
_FIXED: Final[Mapping[str, Any]] = {
    "objective": "binary", "learning_rate": 0.05, "min_sum_hessian_in_leaf": 20, "min_data_in_leaf": 1,
    "lambda_l2": 5, "feature_fraction": 0.7, "bagging_fraction": 0.8, "bagging_freq": 1, "cat_smooth": 20,
    "max_cat_threshold": 16, "seed": 1, "deterministic": True, "force_row_wise": True, "verbose": -1,
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class Settings:
    """``facts`` should have few values. What is known about one of many goes into ``numbers``."""

    facts: tuple[str, ...]
    numbers: tuple[str, ...]
    leaves: int
    rounds: int
    rare: float = 20


@dataclass(frozen=True, slots=True)
class Trees:
    vocabulary: Vocabulary
    numbers: tuple[str, ...]
    booster: lgb.Booster

    def predict(self, table: pa.Table) -> Floats:
        """Return the log-odds of every row."""
        return np.asarray(
            self.booster.predict(_columns(table, self.vocabulary, self.numbers), raw_score=True)
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "facts": self.vocabulary.known,
                "numbers": self.numbers,
                "trees": self.booster.model_to_string(),
            }
        )

    @classmethod
    def from_json(cls, text: str) -> Self:
        """Return the same model. Its predictions have the same digits."""
        saved = json.loads(text)
        known = {fact: tuple(values) for fact, values in saved["facts"].items()}
        return cls(Vocabulary(known), tuple(saved["numbers"]), lgb.Booster(model_str=saved["trees"]))


def fit(table: pa.Table, happened: Floats, weight: Floats, settings: Settings) -> Trees:
    vocabulary = Vocabulary.learn(table, settings.facts, weight, settings.rare)
    rows = lgb.Dataset(
        _columns(table, vocabulary, settings.numbers),
        happened,
        weight=weight,
        categorical_feature=list(range(len(settings.facts))),
        free_raw_data=True,
    )
    booster = lgb.train({**_FIXED, "num_leaves": settings.leaves}, rows, settings.rounds)
    return Trees(vocabulary, settings.numbers, booster)


def _columns(table: pa.Table, vocabulary: Vocabulary, numbers: tuple[str, ...]) -> np.ndarray[Any, Any]:
    known = [table[name].to_numpy().astype(np.float32) for name in numbers]
    return np.column_stack([vocabulary.numbers(table).astype(np.float32), *known])
