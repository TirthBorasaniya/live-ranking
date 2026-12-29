"""Compares the live ranking with the SQL that chose and tested it, and measures what it needs."""

import ctypes
import os
import resource
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Final

import duckdb
import numpy as np
import pyarrow as pa

from live_ranking.features import batch
from live_ranking.learning import trees
from live_ranking.learning.facts import Floats
from live_ranking.learning.kinds import Model
from live_ranking.live import copies
from live_ranking.live.arrays import U64
from live_ranking.live.news import News, Reacted
from live_ranking.live.ranker import LiveRanker, in_order
from live_ranking.live.replay import Stream, replay
from live_ranking.live.state import HOURS, State
from live_ranking.ranking import cases, chosen, methods
from live_ranking.ranking.choose import FRESH_PERCENT, loaded
from live_ranking.ranking.events import COUNTERS, run, table
from live_ranking.ranking.freshness import FRESH, LATE_US
from live_ranking.ranking.methods import Method
from live_ranking.ranking.protocol import DAY, HOUR_US, SETTINGS_DAY
from live_ranking.ranking.ranker import COUNTER_NAMES, EACH, Candidates, rows
from live_ranking.storage.store import HOUR, Store

# Moments that are compared. They lie in every third hour of the day.
MOMENTS: Final = 1000
EVERY_H: Final = 3
# Sums of the same numbers in another order differ in their last digits. What was added and taken away again
# leaves almost nothing instead of nothing.
_CLOSE: Final = 1e-6
_NOTHING: Final = 1e-9
# For measuring: readers whose answers are timed, readers whose candidates the trees learn from, the length of
# the pieces after a restart, and how many seconds come one by one.
READERS: Final = 1000
TEACHERS: Final = 300
PIECE_S: Final = 300
SECONDS: Final = 300


def by_sql(con: duckdb.DuckDBPyConnection, sources: Mapping[str, Method], *, each: int = EACH) -> pa.Table:
    """Return the candidates of all cases and their numbers, as of one minute before each case.

    These are the ones that ``freshness`` calls everything fresh, except that SQL also counts for Flink.
    """
    candidates, made = Candidates(sources, each=each), "CREATE OR REPLACE TABLE found AS"
    for hour, batches in methods.batches(con, FRESH):
        methods.prepare_hour(con, hour)
        candidates.prepare(con, hour)
        for _ in batches:
            candidates.find(con)
            run(con, f"{made} FROM _candidates")
            made = "INSERT INTO found"
    run(
        con,
        f"""CREATE OR REPLACE TABLE asked AS
        SELECT row_number() OVER () AS id, f.case_id, f.post, f.author, c.reader, c.{FRESH} AS time_us
        FROM found f JOIN cases c ON c.id = f.case_id""",
    )
    batch.compute(con, COUNTERS, requests="asked", into="counted")
    counted = f"SELECT case_id, post, {', '.join(COUNTER_NAMES)} FROM counted JOIN asked USING (id)"
    return rows(con, "found", counted)


@dataclass(slots=True)
class Differences:
    """How often live answers were not those of the SQL."""

    answers: int = 0
    posts: int = 0
    numbers: int = 0
    other_posts: int = 0
    other_numbers: int = 0
    other_places: int = 0

    def add(self, expected: pa.Table, posts: U64, known: pa.Table, model: Model) -> None:
        """Compare the live candidates of a case with those of the SQL, and both in the order of a model."""
        wanted = expected["post"].to_numpy()
        self.answers += 1
        self.posts += len(wanted)
        self.other_posts += len(np.setxor1d(wanted, posts))
        if np.array_equal(wanted, posts):
            for name in known.column_names:
                one, other = expected[name].to_numpy(), known[name].to_numpy()
                same = np.isclose(other, one, _CLOSE, _NOTHING, equal_nan=True)
                self.numbers += len(one)
                self.other_numbers += int((~same).sum())
            places = in_order(model, wanted, expected).posts != in_order(model, posts, known).posts
            self.other_places += int(places.sum())

    def report(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in self.__slots__}


def compare(store: Store) -> dict[str, Any]:
    """Compare live answers with the SQL, for moments of the settings day.

    The trees learn from the same moments. They have the size of the chosen ones, but their order says nothing
    about quality.
    """
    day = SETTINGS_DAY
    stream = Stream(State(), replay(store, day - DAY, day + DAY))
    with loaded(store, day - DAY, day + DAY) as con, ThreadPoolExecutor(1) as pool:
        cases.draw(con, day, percent=FRESH_PERCENT)
        run(con, f"DELETE FROM cases WHERE stored_us // {HOUR_US} % {EVERY_H} <> 0")
        run(
            con, f"DELETE FROM cases WHERE id NOT IN (SELECT id FROM cases ORDER BY hash(id) LIMIT {MOMENTS})"
        )
        asked = con.execute("SELECT id, reader, time_us FROM cases ORDER BY id").fetchall()
        live = pool.submit(_candidates, stream, asked)
        expected = by_sql(con, chosen.SOURCES)
        con.register("expected", expected)
        liked = "SELECT a.post IS NOT NULL FROM expected e LEFT JOIN answers a USING (case_id, post)"
        happened = table(con, f"{liked} ORDER BY case_id, post").column(0).to_numpy()
        model = _learned(expected, happened)
        answers = live.result()
    found, of = Differences(), expected["case_id"].to_numpy()
    for (case, *_), (posts, known) in zip(asked, answers, strict=True):
        first, last = np.searchsorted(of, [case, case + 1]).tolist()
        found.add(expected.slice(first, last - first), posts, known, model)
    return {"day": day.date().isoformat(), "every_hours": EVERY_H, **found.report()}


def _candidates(stream: Stream, asked: Sequence[tuple[int, int, int]]) -> list[tuple[U64, pa.Table]]:
    """Let a state follow the stream, and find the candidates of each case at its moment."""
    ranker, found = LiveRanker(stream.state), []
    for _, reader, time_us in asked:
        stream.until(time_us)
        found.append(ranker.find(reader, time_us, time_us - LATE_US))
    return found


def _learned(rows: pa.Table, happened: Any) -> trees.Trees:
    return trees.fit(rows, happened.astype(np.float64), np.ones(len(happened)), chosen.RANKER_SETTINGS)


def measure(store: Store) -> dict[str, Any]:
    """Measure memory, speed and restart of the live ranking, with a full day in memory.

    A new process goes on from a copy, one hour before the end of the settings day. It has missed most of that
    hour, and catches up in pieces of a few minutes. The last minutes come second by second.

    The trees have the size of the chosen ones, but learn from a few readers only.
    """
    end, state = SETTINGS_DAY + DAY, State()
    *hours, news = replay(store, end - HOUR * (HOURS + 1), end)
    for hour in hours:
        state.take(hour)
    likes = news.reactions["like"]
    readers = np.random.default_rng(1).permutation(np.unique(likes.reader))
    model = _learned(*_of_teachers(state, likes, readers[:TEACHERS]))
    with tempfile.TemporaryDirectory() as folder:
        clock = time.perf_counter()
        written = copies.save(state, Path(folder))
        wrote_s = time.perf_counter() - clock
        del state, hours, hour
        measured = _in_a_new_process(Path(folder), model, news, readers[:READERS])
    return {
        "day": SETTINGS_DAY.date().isoformat(),
        "processes_waiting_for_a_processor": os.getloadavg()[0],
        "copy": {"bytes": written, "seconds_to_write": wrote_s},
        **measured,
    }


def _of_teachers(state: State, likes: Reacted, readers: U64) -> tuple[pa.Table, Floats]:
    """Return the candidates of some readers, and which of them they liked in the hour after."""
    ranker, tables, happened = LiveRanker(state), [], []
    for reader in readers.tolist():
        posts, known = ranker.find(reader, state.known_us, state.known_us)
        tables.append(known)
        happened.append(np.isin(posts, likes.post[likes.reader == reader]))
    return pa.concat_tables(tables), np.concatenate(happened).astype(np.float64)


def _in_a_new_process(copy: Path, model: Model, news: News, readers: U64) -> dict[str, Any]:
    """Let a process that holds nothing else go on from a copy. It gets the news piece by piece."""
    context = get_context("spawn")
    ours, theirs = context.Pipe()
    process = context.Process(target=_restarted, args=(theirs, copy), daemon=True)
    clock = time.perf_counter()
    process.start()
    theirs.close()
    try:
        ours.recv()
        began_s = time.perf_counter() - clock
        ours.send((model, readers, news.from_us, news.before_us))
        while not isinstance(asked := ours.recv(), dict):
            ours.send(news.between(*asked))
    finally:
        process.terminate()
        process.join()
    restart = {"starting_the_process": began_s, **asked["restart_seconds"]}
    return {**asked, "restart_seconds": restart}


def _restarted(theirs: Connection, copy: Path) -> None:
    """Go on from a copy, and measure it."""
    theirs.send("started")
    model, readers, from_us, before_us = theirs.recv()

    def timed(do: Callable[[], object]) -> float:
        clock = time.perf_counter()
        do()
        return time.perf_counter() - clock

    clock = time.perf_counter()
    state = copies.load(copy)
    load_s = time.perf_counter() - clock
    ranker = LiveRanker(state, model)

    def take(until_us: int, piece_us: int) -> tuple[list[float], int]:
        """Take in the news up to a moment. Returns the time for each piece, and the number of events."""
        seconds, events = [], 0
        for begin_us in range(state.known_us, until_us, piece_us):
            theirs.send((begin_us, begin_us + piece_us))
            news = theirs.recv()
            events += len(news.posts) + sum(map(len, news.reactions.values()))
            seconds.append(timed(partial(state.take, news)))
        return seconds, events

    live_us = before_us - SECONDS * 1_000_000
    missed, _ = take(live_us, PIECE_S * 1_000_000)
    first_s = timed(lambda: ranker.rank(int(readers[0]), live_us, live_us))
    seconds, events = take(before_us, 1_000_000)
    times = [timed(partial(ranker.rank, reader, before_us, before_us)) for reader in readers.tolist()]
    theirs.send(
        {
            "in_memory": {
                "likes": sum(map(len, state.likes.parts)),
                "reposts": sum(map(len, state.reposts.parts)),
                "posts": sum(map(len, state.posts.parts)),
            },
            "largest_memory_bytes": largest_memory(),
            "ranking": {"answers": len(times), **_spread(times)},
            "one_second_of_news": {"events": events / SECONDS, **_spread(seconds)},
            "restart_seconds": {
                "loading_the_copy": load_s,
                "catching_up": sum(missed),
                "first_answer": first_s,
            },
            "minutes_caught_up": (live_us - from_us) / 60e6,
        }
    )


def largest_memory() -> int:
    """Return the most memory that this process has needed so far, in bytes.

    macOS compresses memory when it runs short, and then leaves it out of ``ru_maxrss``. Its other measure,
    the footprint, counts it.
    """
    if sys.platform != "darwin":
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    # The answer to version 4 of this question has the largest footprint in place 30.
    usage = (ctypes.c_uint64 * 64)()
    if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(os.getpid(), 4, usage):
        raise OSError("macOS does not say how much memory this process needs")
    return usage[30]


def _spread(seconds: Sequence[float]) -> dict[str, float]:
    ms = 1000 * np.array(seconds)
    names = {"median_ms": 0.5, "p95_ms": 0.95, "p99_ms": 0.99, "longest_ms": 1}
    return {name: float(np.quantile(ms, share)) for name, share in names.items()}
