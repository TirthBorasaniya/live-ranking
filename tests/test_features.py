"""The definitions, and the batch engine against the rules written down one event at a time."""

import math
from typing import Any

import duckdb
import pytest

from live_ranking.features import batch
from live_ranking.features.definitions import BadDefinition, Definitions
from tests.plain_features import DEFINITIONS, MINUTE, history, tables, value

LIKES = {"name": "likes", "event": "like", "per": ["post"], "windows": {"10m": "5m"}, "combine": "count"}


def like(minute: float, *, sign: int = 1, counted: float | None = None) -> dict[str, Any]:
    at = int(minute * MINUTE)
    counted_us = at if counted is None else int(counted * MINUTE)
    return {"event": "like", "time_us": at, "counted_us": counted_us, "sign": sign, "post": "p"}


def ask(entry: dict[str, Any], minute: float, *events: dict[str, Any], post: str | None = "p") -> Any:
    empty = {"length": 0, "author": None, "reader": None}
    con = duckdb.connect()
    tables(
        con,
        [event | empty for event in events],
        [{"id": 1, "time_us": int(minute * MINUTE), "post": post, "author": None, "reader": None}],
    )
    batch.compute(con, Definitions.parse({"feature": [entry]}))
    return con.execute("SELECT * EXCLUDE (id) FROM features").fetchall()[0][0]


def test_only_what_became_known_before_the_request_counts() -> None:
    assert ask(LIKES, 100, like(99), like(100 - 1e-6)) == 2
    assert ask(LIKES, 100, like(100), like(101)) == 0


def test_a_window_covers_the_current_step_and_whole_steps_before_it() -> None:
    # At minute 103, the step began at 100. Two whole steps of five minutes before it reach back to 90.
    assert ask(LIKES, 103, like(90), like(89.99)) == 1
    assert ask(LIKES, 105, like(90)) == 0


def test_an_undone_event_leaves_the_step_that_it_counted_for() -> None:
    assert ask(LIKES, 100, like(98), like(99, sign=-1, counted=98)) == 0
    assert ask(LIKES, 98.5, like(98), like(99, sign=-1, counted=98)) == 1, "nobody knew yet"
    # The like itself has left the window. Undoing it must not make the count negative.
    assert ask(LIKES, 100, like(50), like(99, sign=-1, counted=50)) == 0


def test_an_event_fades_step_by_step() -> None:
    fading = LIKES | {"combine": "fading", "half_life": "5m"}
    assert ask(fading, 103, like(102), like(97), like(92)) == 1 + 0.5 + 0.25


def test_the_time_since_the_last_event() -> None:
    since = LIKES | {"combine": "since"}
    assert ask(since, 100, like(95), like(97), like(98, sign=-1, counted=97)) == 180
    assert ask(since, 100, like(80)) is None
    assert ask(since | {"default": -1}, 100, like(80)) == -1


def test_a_missing_key_gives_the_default() -> None:
    assert ask(LIKES, 100, like(99), post=None) is None
    assert ask(LIKES | {"default": 0}, 100, like(99), post=None) == 0
    assert ask(LIKES | {"default": 7}, 100) == 0, "a known post without likes has none"


@pytest.mark.parametrize("part", range(4))
def test_the_batch_engine_follows_the_rules(part: int) -> None:
    con = duckdb.connect(config={"threads": 1})
    for seed in range(part * 25, part * 25 + 25):
        events, requests = history(seed, 40)
        tables(con, events, requests)
        batch.compute(con, DEFINITIONS)
        found = {row[0]: row[1:] for row in con.execute("SELECT * FROM features").fetchall()}
        assert len(found) == len(requests)
        for request in requests:
            for feature, computed in zip(DEFINITIONS.features, found[request["id"]], strict=True):
                expected = value(feature, request, events)
                if computed is None or expected is None:
                    assert computed is expected, (seed, feature.name, request)
                else:
                    assert math.isclose(computed, expected, rel_tol=1e-9, abs_tol=1e-9), (seed, feature.name)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"windows": {"1h": "7m"}}, "not made of"),
        ({"windows": {"7d": "1m"}}, "not made of"),
        ({"windows": {"1 hour": "5m"}}, "not a length"),
        ({"windows": {}}, "needs a window"),
        ({"combine": "average"}, "combine is one of"),
        ({"combine": "sum"}, '"value" belongs to "sum"'),
        ({"value": "price"}, '"value" belongs to "sum"'),
        ({"combine": "fading"}, '"half_life" belongs to "fading"'),
        ({"per": []}, "one or more different keys"),
        ({"per": ["post", "post"]}, "one or more different keys"),
        ({"per": ["time_us"]}, "reserved"),
        ({"per": "post"}, '"per" is a list'),
        ({"default": 1.5}, "does not fit"),
        ({"default": "0"}, "does not fit"),
        ({"default": True}, "does not fit"),
        ({"default": math.nan, "combine": "since"}, "not finite"),
        ({"name": "likes; DROP TABLE x"}, "is not a name"),
        ({"wndows": {}}, "unknown setting wndows"),
    ],
)
def test_a_definition_that_makes_no_sense_is_refused(change: dict[str, Any], reason: str) -> None:
    with pytest.raises(BadDefinition, match=reason):
        Definitions.parse({"feature": [LIKES | change]})
    with pytest.raises(BadDefinition, match="defined twice"):
        Definitions.parse({"feature": [LIKES, LIKES]})
    with pytest.raises(BadDefinition, match="lacks combine"):
        Definitions.parse({"feature": [{key: LIKES[key] for key in LIKES if key != "combine"}]})
