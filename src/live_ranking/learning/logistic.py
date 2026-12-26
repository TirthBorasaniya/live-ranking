"""Logistic regression. Every value of a fact has a weight. The weights of a row add up to its log-odds."""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Final

import numpy as np
import pyarrow as pa
from scipy import sparse
from scipy.optimize import minimize

from live_ranking.learning.facts import Floats, Vocabulary, value

# Keeps the weights of free facts finite where a value has no events.
_HARDLY: Final = 0.01
_ROUNDS: Final = 2000


@dataclass(frozen=True, slots=True)
class Settings:
    """What to learn from.

    ``shrinkage`` pulls the weights of a fact towards 0. A value with this many events keeps about half of its
    weight. ``free`` facts are hardly pulled. Values seen less than ``rare`` times share a weight.
    """

    facts: tuple[str, ...]
    shrinkage: float
    free: tuple[str, ...] = ()
    rare: float = 20


@dataclass(frozen=True, slots=True)
class Logistic:
    start: float
    weights: Mapping[str, Mapping[str, float]]
    others: Mapping[str, float]

    def predict(self, table: pa.Table) -> Floats:
        """Return the log-odds of every row."""
        total = np.full(table.num_rows, self.start)
        for fact, weights in self.weights.items():
            numbers = Vocabulary({fact: tuple(weights)}).numbers(table)[:, 0]
            total += np.array([self.others[fact], *weights.values()])[numbers]
        return total

    def score(self, row: Mapping[str, str | None]) -> float:
        """Return the log-odds of one row."""
        return self.start + sum(
            weights.get(value(row, fact), self.others[fact]) for fact, weights in self.weights.items()
        )

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "Logistic":
        return cls(**json.loads(text))


def fit(table: pa.Table, happened: Floats, weight: Floats, settings: Settings) -> Logistic:
    """Find the weights that make what happened most likely, with a penalty for large ones."""
    vocabulary = Vocabulary.learn(table, settings.facts, weight, settings.rare)
    sizes = np.array(vocabulary.sizes)
    places = vocabulary.numbers(table) + np.cumsum(sizes) - sizes
    rows, facts = places.shape
    design = sparse.csr_matrix(
        (np.ones(rows * facts, np.float32), places.ravel(), np.arange(0, rows * facts + 1, facts)),
        shape=(rows, int(sizes.sum())),
    )
    by_value = design.T.tocsr()
    penalty = np.repeat(
        [_HARDLY if fact in settings.free else settings.shrinkage for fact in settings.facts], sizes
    )
    events = float(weight @ happened)

    def loss(unknown: Floats) -> tuple[float, Floats]:
        log_odds = unknown[0] + design @ unknown[1:]
        surprise = weight * (np.logaddexp(0, log_odds) - happened * log_odds)
        error = weight * (1 / (1 + np.exp(-log_odds)) - happened)
        total = surprise.sum() + (penalty * unknown[1:] ** 2).sum() / 2
        slope = np.concatenate([[error.sum()], by_value @ error + penalty * unknown[1:]])
        return float(total / events), slope / events

    unknown = np.zeros(design.shape[1] + 1)
    unknown[0] = np.log(events / (weight.sum() - events))
    found = minimize(
        loss,
        unknown,
        jac=True,
        method="L-BFGS-B",
        options={"maxiter": _ROUNDS, "maxcor": 20, "ftol": 1e-7, "gtol": 1e-6},
    )
    if found.nit >= _ROUNDS:
        raise RuntimeError("the weights did not settle")
    parts = np.split(found.x[1:], np.cumsum(sizes)[:-1])
    return Logistic(
        float(found.x[0]),
        {
            fact: dict(zip(known, part[1:].tolist(), strict=True))
            for (fact, known), part in zip(vocabulary.known.items(), parts, strict=True)
        },
        {fact: float(part[0]) for fact, part in zip(vocabulary.known, parts, strict=True)},
    )
