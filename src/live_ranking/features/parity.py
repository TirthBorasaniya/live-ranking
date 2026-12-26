"""Compares the features of the two engines, value by value."""

import tempfile
import time
from pathlib import Path
from typing import Any, Final

import duckdb

from live_ranking.features import batch, stream
from live_ranking.features.definitions import Definitions

# Counts, sums and missing values must be the same. Fractions may differ by the last digits of their rounding.
TOLERANCE: Final = 1e-9


class Unproven(Exception):
    """The check did not show that both engines compute the same."""


def check(
    con: duckdb.DuckDBPyConnection, definitions: Definitions, *, shuffle_ms: int = 60_000, memory: str = "4g"
) -> dict[str, Any]:
    """Compute the features of all requests with both engines. Raises if a single value differs.

    The job receives every line up to ``shuffle_ms`` later than its time, in a random order. Its files are
    removed afterwards, because they name accounts.
    """
    if con.execute("SELECT count(*) FROM requests").fetchall() == [(0,)]:
        raise Unproven("there was nothing to compare")
    started = time.monotonic()
    batch.compute(con, definitions)
    batched = time.monotonic()
    with tempfile.TemporaryDirectory() as folder:
        job = stream.Job(Path(folder), memory=memory)
        late = stream.compute(con, definitions, job, shuffle_ms=shuffle_ms)
    streamed = time.monotonic()
    result = compare(con, definitions)
    if late or result["different"]:
        raise Unproven(f"{late} lines came too late, different values per feature: {result['different']}")
    return result | {
        "delivered_late_by_up_to_ms": shuffle_ms,
        "seconds": {"batch": round(batched - started, 1), "stream": round(streamed - batched, 1)},
    }


def compare(
    con: duckdb.DuckDBPyConnection, definitions: Definitions, one: str = "features", other: str = "streamed"
) -> dict[str, Any]:
    """Return how many values were compared, and for each feature how many of them differ, if any do."""
    rows = con.execute(
        f"SELECT (SELECT count(*) FROM {one}), (SELECT count(*) FROM {other}), count(*)"
        f" FROM {one} JOIN {other} USING (id)"
    ).fetchall()[0]
    if len(set(rows)) > 1:
        raise ValueError(f"{rows[0]} and {rows[1]} requests, of which only {rows[2]} are the same")
    different = {}
    for feature in definitions.features:
        a, b = f"a.{feature.name}", f"b.{feature.name}"
        differs = f"{a} IS DISTINCT FROM {b}"
        if not feature.whole:
            close = f"abs({a} - {b}) <= {TOLERANCE} * greatest(abs({a}), abs({b}), 1)"
            differs += f" AND NOT coalesce({close}, false)"
        if count := con.execute(
            f"SELECT count(*) FROM {one} a JOIN {other} b USING (id) WHERE {differs}"
        ).fetchall()[0][0]:
            different[feature.name] = count
    return {
        "requests": rows[0],
        "features": len(definitions.features),
        "values": rows[0] * len(definitions.features),
        "different": different,
    }
