"""Logistic regression on made-up rows whose real chances are known."""

import numpy as np
import pyarrow as pa
import pytest

from live_ranking.learning.facts import Floats, Vocabulary, column, value
from live_ranking.learning.logistic import Logistic, Settings, fit

COLOURS = {"red": 1.0, "green": 0.0, "blue": -1.0}


def odds(probability: float) -> float:
    return float(np.log(probability / (1 - probability)))


def rows(count: int, seed: int = 1) -> tuple[pa.Table, Floats, Floats]:
    """Rows with a colour that matters, a shape that matters only for red, and a day that does not matter."""
    random = np.random.default_rng(seed)
    colour = random.choice(list(COLOURS), count)
    shape = random.choice(["round", "square"], count)
    day = random.choice(["mon", "tue", "wed"], count)
    log_odds = -3 + np.vectorize(COLOURS.get)(colour) + 1.5 * ((colour == "red") & (shape == "round"))
    happened = (random.random(count) < 1 / (1 + np.exp(-log_odds))).astype(np.float64)
    return pa.table({"colour": colour, "shape": shape, "day": day}), happened, log_odds


def test_every_group_gets_its_own_average() -> None:
    table, happened, _ = rows(200_000)
    model = fit(table, happened, np.ones(len(happened)), Settings(("colour*shape", "day"), 1))
    group, predicted = np.array(column(table, "colour*shape").to_pylist()), model.predict(table)
    for name in np.unique(group):
        assert predicted[group == name].mean() == pytest.approx(
            odds(happened[group == name].mean()), abs=0.01
        )
    assert np.ptp(list(model.weights["day"].values())) < 0.05, "the day does not matter"


def test_a_free_fact_alone_gives_the_average_of_each_value() -> None:
    table, happened, _ = rows(20_000)
    model = fit(table, happened, np.ones(len(happened)), Settings(("colour",), 5, free=("colour",)))
    for colour in COLOURS:
        average = happened[np.array(table["colour"]) == colour].mean()
        assert model.score({"colour": colour}) == pytest.approx(odds(average), abs=0.01)


def test_a_value_with_as_many_events_as_the_shrinkage_keeps_half_of_its_weight() -> None:
    kinds, each, usual, events = 100, 4000, 0.01, 40
    happened = np.zeros((kinds, each))
    happened[:, :events] = 1
    happened[0, : int(1.2 * events)] = 1
    table = pa.table({"kind": np.repeat([f"kind-{n}" for n in range(kinds)], each)})
    model = fit(table, happened.ravel(), np.ones(kinds * each), Settings(("kind",), events))
    assert usual * each == events
    assert model.score({"kind": "kind-0"}) - odds(usual) == pytest.approx(np.log(1.2) / 2, abs=0.02)


def test_rare_and_new_values_share_a_weight() -> None:
    table, happened, _ = rows(20_000)
    colour = np.array(table["colour"]).astype(object)
    colour[:15] = [f"odd-{n}" for n in range(15)]
    table = table.set_column(0, "colour", pa.array(colour, pa.string()))
    model = fit(table, happened, np.ones(len(happened)), Settings(("colour",), 1))
    assert set(model.weights["colour"]) == set(COLOURS)
    assert model.score({"colour": "odd-3"}) == model.score({"colour": "never seen"})


def test_rows_can_stand_for_many() -> None:
    """A tenth of the rows without an event, each counting ten times, teaches the same."""
    table, happened, _ = rows(200_000)
    chosen = (happened == 1) | (np.random.default_rng(2).random(len(happened)) < 0.1)
    settings = Settings(("colour*shape",), 1)
    every = fit(table, happened, np.ones(len(happened)), settings).predict(table)
    some = fit(
        table.filter(pa.array(chosen)), happened[chosen], np.where(happened == 1, 1.0, 10.0)[chosen], settings
    )
    assert np.abs(some.predict(table) - every).max() < 0.1


def test_one_row_and_many_rows_get_the_same_answer() -> None:
    table, happened, _ = rows(5000)
    colour = np.array(table["colour"]).astype(object)
    colour[::7] = None
    table = table.set_column(0, "colour", pa.array(colour, pa.string()))
    model = fit(table, happened, np.ones(len(happened)), Settings(("colour", "colour*shape", "day"), 2))
    again = Logistic.from_json(model.to_json())
    assert again == model
    predicted = again.predict(table)
    for place, row in enumerate(table.slice(0, 50).to_pylist()):
        assert again.score(row) == pytest.approx(predicted[place], abs=1e-12)


def test_missing_values_and_pairs_have_names() -> None:
    table = pa.table({"a": ["x", None], "b": ["y", "z"]})
    assert column(table, "a").to_pylist() == ["x", ""]
    assert value({"a": "x", "b": "yz"}, "a*b") != value({"a": "xy", "b": "z"}, "a*b")
    assert column(table, "a*b").to_pylist() == [value(row, "a*b") for row in table.to_pylist()]
    assert Vocabulary({"a": ("",), "b": ("z", "y")}).numbers(table).tolist() == [[0, 2], [1, 1]]
