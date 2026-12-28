"""Chooses the settings of each method on the settings day.

docs/ranker-protocol.md lists the values to choose from and says why. Nothing here reads the test day.
"""

import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

import duckdb

from live_ranking.events import HourUnavailable
from live_ranking.ranking import cases, methods
from live_ranking.ranking.compare import compare, measure
from live_ranking.ranking.events import load
from live_ranking.ranking.methods import CHOICES, POPULAR, SharedLikes
from live_ranking.ranking.protocol import DAY, HISTORY_DAY, HOUR_US, SETTINGS_DAY
from live_ranking.storage.store import Store, missing_hours

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

SHARED: Final = "people who liked the same posts"
# The settings day has three days before it. They show what a longer memory would bring.
MEMORIES_H: Final = (24, 48, 72)
_DATABASE: Final[dict[str, str | bool | int | float | list[str]]] = {
    "autoinstall_known_extensions": "false", "autoload_known_extensions": "false", "memory_limit": "8GB",
    "threads": 4,
}  # fmt: skip


@contextmanager
def loaded(store: Store, start: datetime, end: datetime) -> Iterator[duckdb.DuckDBPyConnection]:
    """Open a database in memory with the posts and likes of the hours in [start, end)."""
    if missing := missing_hours(store.ledger(), start, end):
        raise HourUnavailable(f"{len(missing)} hours from {start:%d %B} on have not been collected")
    with (
        tempfile.TemporaryDirectory() as folder,
        duckdb.connect(config=_DATABASE | {"temp_directory": folder}) as con,
    ):
        load(con, store, start, end)
        yield con


def shared_likes(store: Store) -> dict[str, Any]:
    """Choose the settings for people who liked the same posts, and compare them with the popular posts."""
    with loaded(store, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        told = cases.draw(con, SETTINGS_DAY)

        def early(options: Mapping[str, SharedLikes]) -> dict[str, tuple[float, float]]:
            methods.rank(con, options)
            return averages(con, options)

        chosen, tried = one_after_the_other(SharedLikes(), CHOICES, early)
        methods.rank(con, {SHARED: chosen})
        compared = compare(con, [POPULAR, SHARED])
    return {
        "day": SETTINGS_DAY.date().isoformat(),
        "cases": told,
        "tried": tried,
        "chosen": asdict(chosen),
        "comparison": compared,
        "longer_memory": _longer_memory(store, chosen),
    }


def _longer_memory(store: Store, chosen: SharedLikes) -> dict[str, Any]:
    """Look for shared likes further back. Only the settings day has enough days before it."""
    with loaded(store, HISTORY_DAY, SETTINGS_DAY + DAY) as con:
        cases.draw(con, SETTINGS_DAY)
        options = {f"{hours} hours": replace(chosen, look_back_h=hours) for hours in MEMORIES_H}
        methods.rank(con, options)
        found = compare(con, [POPULAR, *options])
        known = {}
        for hours in MEMORIES_H:
            before = f"since_us < time_us AND until_us >= time_us AND since_us >= time_us - {hours * HOUR_US}"
            share = f"""SELECT count(*) / (SELECT count(*) FROM cases)
                FROM (SELECT DISTINCT id FROM cases JOIN likes USING (reader) WHERE {before})"""
            known[f"{hours} hours"] = con.execute(share).fetchall()[0][0]
    return {"cases_with_an_earlier_like": known, "comparison": found}


def averages(con: duckdb.DuckDBPyConnection, names: Mapping[str, Any]) -> dict[str, tuple[float, float]]:
    """Return the NDCG and the recall of each list, averaged over all cases."""
    _, recalls, ndcgs = measure(con, names)
    return {name: (float(ndcgs[name].mean()), float(recalls[name].mean())) for name in names}


def one_after_the_other[S: DataclassInstance](
    start: S,
    choices: Mapping[str, Sequence[Any]],
    early: Callable[[Mapping[str, S]], Mapping[str, tuple[float, float]]],
) -> tuple[S, list[dict[str, Any]]]:
    """Try the values of one setting after the other. The value with the highest NDCG stays.

    ``early`` returns the NDCG and the recall for each of some named settings.
    """
    best, known, tried = start, dict[S, tuple[float, float]](), []
    for name, values in choices.items():
        options = {str(value): replace(best, **{name: value}) for value in values}
        measured = early({value: each for value, each in options.items() if each not in known})
        known |= {options[value]: found for value, found in measured.items()}
        best = max(options.values(), key=lambda each: known[each][0])
        tried += [
            {"setting": name, "value": value, "ndcg": known[each][0], "recall": known[each][1]}
            | {"chosen": each == best}
            for value, each in zip(values, options.values(), strict=True)
        ]
    return best, tried
