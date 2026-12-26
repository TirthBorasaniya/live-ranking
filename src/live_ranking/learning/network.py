"""A small neural network. It learns a vector for every value of a fact, and combines the vectors of a row.

PyTorch only runs while it learns, in a process of its own: on a Mac, PyTorch and LightGBM cannot share one.
The finished network is a few arrays, and predictions need nothing but numpy.
"""

import json
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pyarrow as pa
from numpy.typing import NDArray

from live_ranking.learning.facts import Floats, Vocabulary

Arrays = dict[str, NDArray[np.float32]]


@dataclass(frozen=True, slots=True)
class Settings:
    """``pairs`` adds the product of every two vectors. ``layers`` are the sizes of hidden layers above them.

    ``shrinkage`` has the same meaning as in logistic regression. ``passes`` is how often it sees every row.
    The result is the average of ``copies`` networks with different starting points.
    """

    facts: tuple[str, ...]
    width: int
    pairs: bool
    layers: tuple[int, ...]
    shrinkage: float
    vector_shrinkage: float
    passes: int
    speed: float
    dropout: float = 0.0
    copies: int = 3
    rare: float = 20


@dataclass(frozen=True, slots=True)
class Network:
    vocabulary: Vocabulary
    settings: Settings
    copies: Sequence[Arrays]

    def predict(self, table: pa.Table) -> Floats:
        """Return the log-odds of every row."""
        sizes = np.array(self.vocabulary.sizes)
        places = self.vocabulary.numbers(table) + np.cumsum(sizes) - sizes
        total: Floats = np.mean([_combine(copy, places, self.settings) for copy in self.copies], axis=0)
        return total


def fit(table: pa.Table, happened: Floats, weight: Floats, settings: Settings) -> Network:
    vocabulary = Vocabulary.learn(table, settings.facts, weight, settings.rare)
    sizes = np.array(vocabulary.sizes)
    places = vocabulary.numbers(table) + np.cumsum(sizes) - sizes
    with tempfile.TemporaryDirectory() as folder:
        np.savez(
            Path(folder) / "rows.npz", places=places, happened=happened, weight=weight, values=sizes.sum()
        )
        (Path(folder) / "settings.json").write_text(json.dumps(asdict(settings)))
        run = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "live_ranking.learning.network_training", folder],
            capture_output=True,
            text=True,
        )
        if run.returncode:
            raise RuntimeError(f"the network did not learn: {run.stderr[-2000:]}")
        copies = []
        for number in range(settings.copies):
            with np.load(Path(folder) / f"copy{number}.npz") as arrays:
                copies.append(dict(arrays))
    return Network(vocabulary, settings, copies)


def _combine(copy: Arrays, places: NDArray[np.int64], settings: Settings) -> Floats:
    """Do what the module in ``network_training`` does. A test compares both."""
    total: NDArray[np.float32] = copy["start"] + copy["weights.weight"][places, 0].sum(axis=1)
    vectors = copy["vectors.weight"][places]
    if settings.pairs:
        total += ((vectors.sum(axis=1) ** 2) - (vectors**2).sum(axis=1)).sum(axis=1) / 2
    if settings.layers:
        signal, last = vectors.reshape(len(places), -1), len(settings.layers)
        for number in range(last):
            signal = np.maximum(signal @ copy[f"layers.{number}.weight"].T + copy[f"layers.{number}.bias"], 0)
        total += (signal @ copy[f"layers.{last}.weight"].T + copy[f"layers.{last}.bias"])[:, 0]
    return total.astype(np.float64)
