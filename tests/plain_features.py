"""The rules for features, written down one event at a time, to compare the engines with."""

import random
from collections.abc import Mapping, Sequence
from typing import Any

import duckdb
import pyarrow as pa

from live_ranking.features.definitions import Definitions, Feature

MINUTE = 60_000_000
# Everything that a definition can ask for, in two sets of keys.
DEFINITIONS = Definitions.parse(
    {
        "feature": [
            {
                "name": "likes",
                "event": "like",
                "per": ["post"],
                "windows": {"10m": "5m", "30m": "5m", "1h": "20m"},
                "combine": "count",
            },
            {
                "name": "trend",
                "event": "like",
                "per": ["post"],
                "windows": {"1h": "10m"},
                "combine": "fading",
                "half_life": "7m",
            },
            {
                "name": "quiet",
                "event": "like",
                "per": ["post"],
                "windows": {"30m": "10m"},
                "combine": "since",
                "default": -1.0,
            },
            {
                "name": "pair",
                "event": "like",
                "per": ["reader", "author"],
                "windows": {"1h": "30m"},
                "combine": "count",
                "default": 0,
            },
            {
                "name": "words",
                "event": "post",
                "per": ["author"],
                "windows": {"1h": "10m"},
                "combine": "sum",
                "value": "length",
            },
            {
                "name": "posts",
                "event": "post",
                "per": ["author"],
                "windows": {"30m": "10m"},
                "combine": "count",
            },
            {
                "name": "silence",
                "event": "post",
                "per": ["author"],
                "windows": {"1h": "10m"},
                "combine": "since",
            },
        ]
    }
)


def value(feature: Feature, request: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> float | None:
    if any(request[key] is None for key in feature.per):
        return feature.default
    now = request["time_us"] // feature.step_us
    relevant = [
        event
        for event in events
        if event["event"] == feature.event
        and all(event[key] == request[key] for key in feature.per)
        and event["time_us"] < request["time_us"]
    ]
    if feature.combine == "since":
        times = [event["time_us"] for event in relevant if event["sign"] > 0]
        if not times or max(times) < (now - feature.steps) * feature.step_us:
            return feature.default
        return float(request["time_us"] - max(times)) / 1e6
    total = 0.0
    for event in relevant:
        age = now - event["counted_us"] // feature.step_us
        if age <= feature.steps:
            amount = event["sign"] * (event[feature.value] if feature.value else 1)
            total += amount * (
                0.5 ** (age * feature.step_us / feature.half_life_us) if feature.half_life_us else 1
            )
    return total


Rows = list[dict[str, Any]]


def history(seed: int, size: int, *, start: int = 1000 * MINUTE, scene: str = "") -> tuple[Rows, Rows]:
    """Make up events and requests of a few posts, authors and readers.

    They include ties, undone likes and missing keys.
    """
    rng = random.Random(seed)
    # A coarse clock makes events and requests fall on the same moment, and on the border between two steps.
    clock = rng.choice((1, 1000, MINUTE, 5 * MINUTE))
    span = rng.choice((10, 90, 300)) * MINUTE

    def moment() -> int:
        return start + rng.randrange(span) // clock * clock

    def keys() -> dict[str, Any]:
        names = {"post": 3, "author": 2, "reader": 2}
        return {
            key: None if rng.random() < 0.05 else f"{scene}{key}{rng.randrange(n)}"
            for key, n in names.items()
        }

    events: Rows = []
    for _ in range(size):
        time_us, kind = moment(), rng.choice(("like", "like", "post", "other"))
        event = {
            "event": kind,
            "time_us": time_us,
            "counted_us": time_us,
            "sign": 1,
            "length": rng.randrange(300),
        } | keys()
        events.append(event)
        if rng.random() < 0.3:
            events.append(event | {"time_us": max(time_us, moment()), "sign": -1})
    return events, [{"id": n, "time_us": moment()} | keys() for n in range(size)]


def tables(
    con: duckdb.DuckDBPyConnection, events: Sequence[Mapping[str, Any]], requests: Sequence[Mapping[str, Any]]
) -> None:
    keys = "post VARCHAR, author VARCHAR, reader VARCHAR"
    con.execute(
        "CREATE OR REPLACE TABLE events "
        f"(event VARCHAR, time_us BIGINT, counted_us BIGINT, sign TINYINT, length BIGINT, {keys})"
    )
    con.execute(f"CREATE OR REPLACE TABLE requests (id BIGINT, time_us BIGINT, {keys})")
    for name, rows in (("events", events), ("requests", requests)):
        if rows:
            con.register("made_up", pa.Table.from_pylist([dict(row) for row in rows]))
            con.execute(f"INSERT INTO {name} BY NAME FROM made_up")
            con.unregister("made_up")
