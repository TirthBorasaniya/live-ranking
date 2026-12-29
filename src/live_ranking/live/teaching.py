"""Lets a model learn from answers that the live ranker would have given.

It learns from the same numbers that it gets later, so none of them can mean something else then. The next day
decides whether it is used: its order has to beat the best method that learns nothing.
"""

import json
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa

from live_ranking.learning import trees
from live_ranking.learning.facts import Floats
from live_ranking.learning.kinds import Model
from live_ranking.learning.measures import by_people, gained, ndcg, ratio, with_interval
from live_ranking.live.arrays import U64
from live_ranking.live.ranker import LiveRanker, in_order
from live_ranking.live.replay import Stream, replay
from live_ranking.live.state import State
from live_ranking.ranking import cases, chosen
from live_ranking.ranking.choose import FRESH_PERCENT, OTHERS, loaded
from live_ranking.ranking.events import run
from live_ranking.ranking.methods import POPULAR
from live_ranking.ranking.protocol import DAY, LEARNING_DAYS, SEEN_FIRST, SETTINGS_DAY
from live_ranking.ranking.ranker import SHARED
from live_ranking.storage.store import Store

FILE: Final = "live-model.json"
RANKER: Final = "ranker"
# Cases that the model learns from, and cases of the day after that judge it.
TEACHERS: Final = 5000
JUDGES: Final = 1500


class NoModel(Exception):
    """There is no model that may be used."""


@dataclass(frozen=True, slots=True)
class _Case:
    time_us: int
    reader: int
    people: int
    liked: list[int]


@dataclass(frozen=True, slots=True)
class _Answer:
    """What the live ranker knew about its candidates. ``liked`` has the posts that the reader liked next."""

    people: int
    posts: U64
    known: pa.Table
    liked: U64


def teach(store: Store, folder: Path) -> dict[str, Any]:
    """Learn on the second learning day, compare on the settings day, and keep the model if it is better."""
    days = LEARNING_DAYS[-1], SETTINGS_DAY
    start, end = days[0] - DAY, days[-1] + DAY
    with loaded(store, start, end) as con:
        teachers, judges = (_drawn(con, *of) for of in zip(days, (TEACHERS, JUDGES), strict=True))
    stream = Stream(State(), replay(store, start, end))
    rows = [_to_learn_from(answer, seed) for seed, answer in enumerate(_answers(stream, teachers))]
    known, happened, weight = zip(*rows, strict=True)
    model = trees.fit(
        pa.concat_tables(known), np.concatenate(happened), np.concatenate(weight), chosen.RANKER_SETTINGS
    )
    compared = _compared(model, _answers(stream, judges))
    better = compared["more_ndcg"]["low"] > 0
    about = {
        "learned_on": days[0].date().isoformat(),
        "cases_to_learn_from": len(teachers),
        "rows_to_learn_from": sum(map(len, happened)),
        "settings": asdict(chosen.RANKER_SETTINGS),
        "compared_on": days[1].date().isoformat(),
        **compared,
        "used": better,
    }
    if better:
        (folder / FILE).write_text(json.dumps({"about": about, "model": model.to_json()}))
    return about


def taught(folder: Path) -> tuple[str, Model]:
    """Return the model that is in use, and a name that tells it from others."""
    try:
        saved = (folder / FILE).read_bytes()
    except FileNotFoundError as error:
        raise NoModel("no model has learned for the live ranking yet") from error
    return sha256(saved).hexdigest()[:8], trees.Trees.from_json(json.loads(saved)["model"])


def _drawn(con: duckdb.DuckDBPyConnection, day: datetime, count: int) -> list[_Case]:
    """Draw cases of a day, in the order of time."""
    cases.draw(con, day, percent=FRESH_PERCENT)
    run(con, f"DELETE FROM cases WHERE id NOT IN (SELECT id FROM cases ORDER BY hash(id) LIMIT {count})")
    rows = con.execute("""SELECT any_value(c.time_us), any_value(c.reader), any_value(c.people), list(a.post)
        FROM cases c JOIN answers a ON a.case_id = c.id GROUP BY c.id ORDER BY c.id""")
    return [_Case(*row) for row in rows.fetchall()]


def _answers(stream: Stream, asked: Iterable[_Case]) -> Iterator[_Answer]:
    """Let a state follow the stream, and ask the live ranker at the moment of each case."""
    ranker = LiveRanker(stream.state)
    for case in asked:
        stream.until(case.time_us)
        posts, known = ranker.find(case.reader, case.time_us, case.time_us)
        yield _Answer(case.people, posts, known, np.array(case.liked, np.uint64))


def _to_learn_from(answer: _Answer, seed: int) -> tuple[pa.Table, Floats, Floats]:
    """Return all right answers and some of the other candidates, which stand for the rest of them."""
    happened = np.isin(answer.posts, answer.liked)
    others = np.flatnonzero(~happened)
    some = np.random.default_rng(seed).permutation(others)[:OTHERS]
    rows = np.sort(np.concatenate([np.flatnonzero(happened), some]))
    weight = np.where(happened[rows], 1, len(others) / max(len(some), 1))
    return answer.known.take(pa.array(rows)), happened[rows].astype(np.float64), weight


def _compared(model: Model, answers: Iterable[_Answer]) -> dict[str, Any]:
    """Compare the order of a model with that of the people who liked the same posts."""
    people, right = list[int](), list[int]()
    found: dict[str, list[tuple[int, int]]] = {SHARED: [], RANKER: []}
    for number, answer in enumerate(answers):
        people.append(answer.people)
        right.append(len(answer.liked))
        orders = {SHARED: _by_shared_likes(answer), RANKER: in_order(model, answer.posts, answer.known).posts}
        for name, posts in orders.items():
            places = 1 + np.flatnonzero(np.isin(posts, answer.liked))
            found[name] += [(number, place) for place in places.tolist()]
    early = [_early(right, places) for places in found.values()]
    sums = by_people(np.array(people), *early, np.ones(len(people)))
    return {
        "cases": len(people),
        "ndcg": {
            name: with_interval(sums, partial(ratio, part=number, whole=-1))
            for number, name in enumerate(found)
        },
        "more_ndcg": with_interval(sums, partial(gained, simpler=0, other=1)),
    }


def _early(right: Sequence[int], places: Sequence[tuple[int, int]]) -> Floats:
    case, place = np.array(places, np.int64).reshape(-1, 2).T
    return ndcg(np.array(right), case, place, first=SEEN_FIRST)


def _by_shared_likes(answer: _Answer) -> U64:
    """Return the posts in the order of shared likes, and then the popular ones."""
    popular, shared = (answer.known[f"{name}_place"].to_numpy() for name in (POPULAR, SHARED))
    return answer.posts[np.lexsort((popular, shared))]
