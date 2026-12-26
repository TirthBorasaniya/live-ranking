"""Both must find a combination of facts that a sum of weights cannot express."""

import json
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from live_ranking.learning import logistic, network, trees
from live_ranking.learning.facts import Floats
from live_ranking.learning.measures import losses


def rows(count: int, seed: int) -> tuple[pa.Table, Floats, Floats]:
    """An event is likely if colour and shape fit together, and more likely with a higher number."""
    random = np.random.default_rng(seed)
    colour, shape = random.integers(0, 4, count), random.integers(0, 4, count)
    number = random.normal(size=count)
    log_odds = -2.5 + 2.0 * (colour == shape) + 0.5 * number
    happened = (random.random(count) < 1 / (1 + np.exp(-log_odds))).astype(np.float64)
    text = [np.array(["a", "b", "c", "d"])[each] for each in (colour, shape)]
    step = np.char.mod("%d", np.floor(2 * number))
    return pa.table({"colour": text[0], "shape": text[1], "step": step, "number": number}), happened, log_odds


TREES = trees.Settings(("colour", "shape"), ("number",), leaves=8, rounds=300)
NETWORK = network.Settings(
    ("colour", "shape", "step"),
    width=4,
    pairs=True,
    layers=(8,),
    shrinkage=1,
    vector_shrinkage=0.1,
    passes=12,
    speed=0.03,
    dropout=0.1,
    copies=1,
)


@pytest.fixture(scope="module")
def learned() -> dict[str, Any]:
    table, happened, _ = rows(60_000, seed=1)
    weight = np.ones(len(happened))
    return {
        "sum": logistic.fit(table, happened, weight, logistic.Settings(("colour", "shape", "step"), 1)),
        "trees": trees.fit(table, happened, weight, TREES),
        "network": network.fit(table, happened, weight, NETWORK),
    }


def test_the_combination_is_found(learned: dict[str, Any]) -> None:
    table, happened, log_odds = rows(20_000, seed=2)
    loss = {name: losses(model.predict(table), happened).mean() for name, model in learned.items()}
    best = losses(log_odds, happened).mean()
    for name in ("trees", "network"):
        assert (loss["sum"] - loss[name]) / (loss["sum"] - best) > 0.9


def test_new_and_missing_values_are_answered(learned: dict[str, Any]) -> None:
    row: dict[str, Any] = {"colour": "a", "shape": "a", "step": "0", "number": 0.0}
    changes: list[dict[str, Any]] = [
        {},
        {"colour": None},
        {"colour": "new"},
        {"step": "99"},
        {"number": None},
    ]
    table = pa.Table.from_pylist([row | change for change in changes])
    for name in ("trees", "network"):
        found = learned[name].predict(table)
        assert np.isfinite(found).all()
        assert found[1] == found[2], "both are values that it has not learned"


def test_the_same_rows_give_the_same_model() -> None:
    table, happened, _ = rows(5000, seed=3)
    weight = np.ones(5000)
    for one, other in (
        [trees.fit(table, happened, weight, replace(TREES, rounds=10)) for _ in range(2)],
        [network.fit(table, happened, weight, replace(NETWORK, passes=1)) for _ in range(2)],
    ):
        assert (one.predict(table) == other.predict(table)).all()


def test_numpy_repeats_what_pytorch_learned(tmp_path: Path) -> None:
    """The comparison runs in a process of its own, as the training does."""
    (tmp_path / "settings.json").write_text(json.dumps(asdict(NETWORK)))
    code = """
import json, sys, numpy as np, torch
from live_ranking.learning.network_training import arrays, learn
random, folder = np.random.default_rng(4), sys.argv[1]
places = random.integers(0, 9, (4000, 3))
rows = {"places": places, "happened": random.random(4000) < 0.2, "weight": np.ones(4000), "values": 9}
network = learn(rows, json.load(open(f"{folder}/settings.json")), seed=1)
answers = network(torch.from_numpy(places)).detach().numpy()
np.savez(f"{folder}/out.npz", places=places, answers=answers, **arrays(network))
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, capture_output=True)
    with np.load(tmp_path / "out.npz") as stored:
        found = network._combine(dict(stored), stored["places"], NETWORK)
        assert np.abs(found - stored["answers"]).max() < 1e-5
        assert np.ptp(found) > 0.1, "it has learned something"


def test_pytorch_stays_out_of_this_process(learned: dict[str, Any]) -> None:
    assert "torch" not in sys.modules


def test_a_failed_training_is_explained() -> None:
    table, happened, _ = rows(100, seed=5)
    with pytest.raises(RuntimeError, match="the network did not learn"):
        network.fit(table, happened, np.ones(100), replace(NETWORK, width=-1))
