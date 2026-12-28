"""Chooses the settings of each method on the settings day.

docs/ranker-protocol.md lists the values to choose from and says why. Nothing here reads the test day.
"""

import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import duckdb
import pyarrow as pa

from live_ranking.events import HourUnavailable
from live_ranking.learning.facts import Floats
from live_ranking.learning.kinds import Model, learn
from live_ranking.ranking import cases, chosen, methods, ranker, towers
from live_ranking.ranking import freshness as fresh
from live_ranking.ranking.compare import compare, measure
from live_ranking.ranking.descriptions import Descriptions
from live_ranking.ranking.events import load, run
from live_ranking.ranking.methods import (
    AUTHOR_CHOICES,
    CHOICES,
    POPULAR,
    KnownAuthors,
    Method,
    SharedLikes,
)
from live_ranking.ranking.models import KINDS
from live_ranking.ranking.protocol import (
    DAY,
    HISTORY_DAY,
    HOUR_US,
    LEARNING_DAYS,
    SETTINGS_DAY,
    WORTH_KEEPING,
)
from live_ranking.ranking.ranker import (
    SOURCES,
    Candidates,
    add_to_lists,
    found_by,
    hourly_rows,
    numbers_from,
    with_facts,
)
from live_ranking.ranking.towers import FoundByTowers, Towers
from live_ranking.storage.store import Store, missing_hours

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

# The methods from the simplest to the most complex. The kinds of models of the ranker follow.
AUTHORS: Final = "known authors"
SHARED: Final = "people who liked the same posts"
TOWERS: Final = "two towers"
# The ranker with and without the last of them.
WITH: Final = "with the two towers"
WITHOUT: Final = "without the two towers"
# The settings day has three days before it. They show what a longer memory would bring.
MEMORIES_H: Final = (24, 48, 72)
# The towers learn from the likes of more readers than the cases have, because there is one vector per author.
TEACHERS_PERCENT: Final = 20
# The ranker learns from all right answers and from this many other posts per case.
OTHERS: Final = 30
# Fresh counters differ for every case, so they are measured for fewer readers.
FRESH_PERCENT: Final = 1
# Files in the private folder of the ranker, next to the collected data.
DESCRIBED: Final = "descriptions"
LEARNED: Final = "towers.npz"
LEARNED_ON_THE_FIRST_DAY: Final = "towers-of-the-first-day.npz"

_DATABASE: Final[dict[str, str | bool | int | float | list[str]]] = {
    "autoinstall_known_extensions": "false", "autoload_known_extensions": "false", "memory_limit": "6GB",
    "threads": 4,
}  # fmt: skip


@contextmanager
def loaded(
    store: Store, start: datetime, end: datetime, *, sealed: bool = True
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Open a database in memory with the posts and likes of the hours in [start, end), as ``load`` does."""
    if missing := missing_hours(store.ledger(), start, end):
        raise HourUnavailable(f"{len(missing)} hours from {start:%d %B} on have not been collected")
    with (
        tempfile.TemporaryDirectory() as folder,
        duckdb.connect(config=_DATABASE | {"temp_directory": folder}) as con,
    ):
        con.execute("SET enable_progress_bar = false")
        # Two days take 1.6 GB this way, and 2.5 GB otherwise.
        con.execute("ATTACH ':memory:' AS days (COMPRESS)")
        con.execute("USE days")
        load(con, store, start, end, sealed=sealed)
        yield con


def shared_likes(store: Store) -> dict[str, Any]:
    """Choose the settings for people who liked the same posts, and measure what a longer memory brings."""
    best, found = _of_method(store, SHARED, SharedLikes(), CHOICES)
    return found | {"longer_memory": _longer_memory(store, best)}


def known_authors(store: Store) -> dict[str, Any]:
    """Choose the settings for posts by authors whom the reader liked."""
    return _of_method(store, AUTHORS, KnownAuthors(), AUTHOR_CHOICES)[1]


def _of_method[S: (SharedLikes, KnownAuthors)](
    store: Store, name: str, start: S, choices: Mapping[str, Sequence[float]]
) -> tuple[S, dict[str, Any]]:
    """Choose the settings of a method that does not learn, and compare it with the popular posts."""
    with loaded(store, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        told = cases.draw(con, SETTINGS_DAY)

        def early(options: Mapping[str, S]) -> dict[str, tuple[float, float]]:
            methods.rank(con, options)
            return averages(con, options)

        best, tried = one_after_the_other(start, choices, early)
        methods.rank(con, {name: best})
        compared = compare(con, [POPULAR, name])
    return best, {
        "day": SETTINGS_DAY.date().isoformat(),
        "cases": told,
        "tried": tried,
        "chosen": asdict(best),
        "comparison": compared,
    }


def _longer_memory(store: Store, best: SharedLikes) -> dict[str, Any]:
    """Look for shared likes further back. Only the settings day has enough days before it."""
    with loaded(store, HISTORY_DAY, SETTINGS_DAY + DAY) as con:
        cases.draw(con, SETTINGS_DAY)
        options = {f"{hours} hours": replace(best, look_back_h=hours) for hours in MEMORIES_H}
        methods.rank(con, options)
        found = compare(con, [POPULAR, *options])
        known = {}
        for hours in MEMORIES_H:
            before = f"since_us < time_us AND until_us >= time_us AND since_us >= time_us - {hours * HOUR_US}"
            share = f"""SELECT count(*) / (SELECT count(*) FROM cases)
                FROM (SELECT DISTINCT id FROM cases JOIN likes USING (reader) WHERE {before})"""
            known[f"{hours} hours"] = con.execute(share).fetchall()[0][0]
    return {"cases_with_an_earlier_like": known, "comparison": found}


def two_towers(store: Store, folder: Path) -> dict[str, Any]:
    """Choose the settings of the two towers, which learn on the learning days.

    Keeps the chosen ones in ``folder``, and others with the same settings that learned on the first of these
    days only. The ranker takes those. It learns on the second day, when the likes are new to them.
    """
    known = Descriptions.read(folder / DESCRIBED, (HISTORY_DAY, *LEARNING_DAYS))
    longest = max(int(likes) for likes in towers.CHOICES["likes"])
    days = []
    for day in LEARNING_DAYS:
        with loaded(store, day - DAY, day + DAY) as con:
            cases.draw(con, day, percent=TEACHERS_PERCENT)
            days.append(towers.examples(con, known, longest))
    hours = [hour for of_day in days for hour in of_day]
    offered = Descriptions.read(folder / DESCRIBED, (SETTINGS_DAY - DAY, SETTINGS_DAY))
    with loaded(store, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        told = cases.draw(con, SETTINGS_DAY)
        learned: dict[towers.Settings, Towers] = {}

        def early(options: Mapping[str, towers.Settings]) -> dict[str, tuple[float, float]]:
            learned.update({each: towers.learn(hours, known, each) for each in options.values()})
            methods.rank(con, {name: FoundByTowers(learned[each], offered) for name, each in options.items()})
            return averages(con, options)

        best, tried = one_after_the_other(towers.Settings(), towers.CHOICES, early)
        methods.rank(con, {TOWERS: FoundByTowers(learned[best], offered)})
        compared = compare(con, [POPULAR, TOWERS])
    learned[best].save(folder / LEARNED)
    towers.learn(days[0], known, best).save(folder / LEARNED_ON_THE_FIRST_DAY)
    return {
        "day": SETTINGS_DAY.date().isoformat(),
        "cases": told,
        "cases_to_learn_from": sum(len(hour["answers"]) for hour in hours),
        "authors_with_a_vector": len(learned[best].authors),
        "tried": tried,
        "chosen": asdict(best),
        "comparison": compared,
    }


def sources(folder: Path, learned: str, days: Sequence[datetime]) -> dict[str, Method]:
    """Return the chosen methods that find posts, with the towers from a file and what the posts are about."""
    known = Towers.read(folder / learned)
    if known.settings != chosen.TOWERS:
        raise ValueError(f"{learned} learned with other settings than the chosen ones")
    found = FoundByTowers(known, Descriptions.read(folder / DESCRIBED, days))
    return {
        ranker.AUTHORS: chosen.KNOWN_AUTHORS, ranker.SHARED: chosen.SHARED_LIKES, ranker.TOWERS: found,
    }  # fmt: skip


def second_step(store: Store, folder: Path) -> dict[str, Any]:
    """Choose the model that orders what the other methods found, and compare all of them.

    The models learn on the second learning day.
    """
    day, seconds, clock = LEARNING_DAYS[-1], dict[str, float](), time.monotonic()

    def done(step: str) -> None:
        nonlocal clock
        seconds[step] = round(time.monotonic() - clock, 1)
        clock = time.monotonic()

    with loaded(store, day - DAY, day + DAY) as con:
        done("loading two days")
        cases.draw(con, day)
        rows = _to_learn_from(con, sources(folder, LEARNED_ON_THE_FIRST_DAY, (day - DAY, day)))
    done("finding candidates and counting")
    wanted = {f"{kind.name} {n}": (kind, each) for kind in KINDS for n, each in enumerate(kind.settings)}
    models = learn(rows, wanted, at_once=1)
    done("learning all models")
    with loaded(store, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        told, two_days = cases.draw(con, SETTINGS_DAY), (SETTINGS_DAY - DAY, SETTINGS_DAY)
        first_step = sources(folder, LEARNED, two_days)
        names = (AUTHORS, SHARED, TOWERS)
        methods.rank(con, dict(zip(names, first_step.values(), strict=True)))
        done("the methods of the first step on the settings day")
        reached = rank_with(con, Candidates(sources(folder, LEARNED_ON_THE_FIRST_DAY, two_days)), models)
        done("all models on the settings day")
        early = averages(con, models)
        tried, best = {}, {}
        for kind in KINDS:
            options = [name for name, (each, _) in wanted.items() if each is kind]
            best[kind.name] = max(options, key=lambda name: early[name][0])
            tried[kind.name] = [
                {"settings": asdict(wanted[name][1]), "ndcg": early[name][0], "recall": early[name][1]}
                | {"chosen": name == best[kind.name]}
                for name in options
            ]
            con.execute("UPDATE lists SET method = ? WHERE method = ?", [kind.name, best[kind.name]])
        compared = compare(con, [POPULAR, *names, *best])
    return {
        "day": SETTINGS_DAY.date().isoformat(),
        "cases": told,
        "rows_to_learn_from": rows[0].num_rows,
        "right_answers_among_them": int(rows[1].sum()),
        "right_answers_among_the_candidates": reached,
        "tried": tried,
        "comparison": compared,
        "seconds": seconds,
    }


def _to_learn_from(
    con: duckdb.DuckDBPyConnection, found: Mapping[str, Method]
) -> tuple[pa.Table, Floats, Floats]:
    """Return what is known about some posts of each case, which of them were liked, and their weights."""
    rows = with_facts(pa.concat_tables(list(hourly_rows(con, Candidates(found, others=OTHERS)))))
    return rows, rows["happened"].to_numpy(), rows["weight"].to_numpy()


def without_towers(store: Store, folder: Path) -> dict[str, Any]:
    """Compare the chosen ranker with one that does without the two towers.

    This one gets no posts from them, and knows neither their places nor their scores. It learns and is
    measured in the same way.
    """
    day, two_days = LEARNING_DAYS[-1], (SETTINGS_DAY - DAY, SETTINGS_DAY)
    kind = next(each for each in KINDS if each.name == chosen.RANKER)
    takes = {WITH: SOURCES, WITHOUT: [source for source in SOURCES if source != ranker.TOWERS]}
    models: dict[str, Model] = {}
    with loaded(store, day - DAY, day + DAY) as con:
        cases.draw(con, day)
        every = sources(folder, LEARNED_ON_THE_FIRST_DAY, (day - DAY, day))
        for name, some in takes.items():
            rows = _to_learn_from(con, {source: every[source] for source in every if source in some})
            settings = replace(chosen.RANKER_SETTINGS, numbers=numbers_from(some))
            models[name] = kind.learn(*rows, settings)
    with loaded(store, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        told = cases.draw(con, SETTINGS_DAY)
        run(con, methods.NO_LISTS)
        every = sources(folder, LEARNED_ON_THE_FIRST_DAY, two_days)
        reached = rank_with(con, Candidates(every), models, takes)
        readers = compare(con, [WITH, WITHOUT])["readers"]
    less = readers["all"]["methods"][WITHOUT]["more_ndcg_than"][WITH]
    return {
        "day": SETTINGS_DAY.date().isoformat(),
        "cases": told,
        "numbers": {name: len(numbers_from(some)) for name, some in takes.items()},
        "right_answers_among_the_candidates": {
            WITH: reached["all"],
            WITHOUT: reached[f"all but {ranker.TOWERS}"],
        },
        "readers": readers,
        "loss": {"value": -less["value"], "low": -less["high"], "high": -less["low"]},
        "left_out": -less["value"] < WORTH_KEEPING,
    }


def rank_with(
    con: duckdb.DuckDBPyConnection,
    candidates: Candidates,
    models: Mapping[str, Model],
    takes: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, float]:
    """Add the order of each model to ``lists``. Returns which share of the right answers it could find.

    The share is given for the candidates of all methods together, of each one, and of all but one.
    ``takes`` names the methods whose posts a model gets, if not of all.
    """
    any_of: dict[str, Sequence[str]] = {"all": SOURCES, **{source: [source] for source in SOURCES}}
    any_of |= {f"all but {source}": [each for each in SOURCES if each != source] for source in SOURCES}
    counts = ", ".join(
        f"count(*) FILTER ({' OR '.join(f'{source}_place IS NOT NULL' for source in some)})"
        for some in any_of.values()
    )
    reached, number = [0] * len(any_of), 0
    for rows in hourly_rows(con, candidates):
        con.register("_told", rows)
        found = con.execute(f"SELECT {counts} FROM _told SEMI JOIN answers USING (case_id, post)").fetchall()[
            0
        ]
        reached, number = (
            [one + more for one, more in zip(reached, found, strict=True)],
            number + rows.num_rows,
        )
        con.unregister("_told")
        known = with_facts(rows)
        for name, model in models.items():
            some = found_by(known, takes[name]) if takes else known
            add_to_lists(con, name, some, model)
    ((answers, drawn),) = con.execute(
        "SELECT (SELECT count(*) FROM answers), (SELECT count(*) FROM cases)"
    ).fetchall()
    shares = {name: count / answers for name, count in zip(any_of, reached, strict=True)}
    return shares | {"candidates_per_case": number / drawn}


def three_rankers(store: Store) -> tuple[dict[str, Model], fresh.Replay]:
    """Let the chosen ranker learn three times on the second learning day, each time from what one side knows.

    The hourly one is the ranker that is compared with the other methods.
    """
    day = LEARNING_DAYS[-1]
    kind = next(each for each in KINDS if each.name == chosen.RANKER)
    with loaded(store, day - DAY, day + DAY) as con:
        cases.draw(con, day)
        replay = fresh.collect(con, chosen.SOURCES, others=OTHERS)
        return fresh.learn(con, kind, chosen.RANKER_SETTINGS), replay


def freshness(store: Store) -> dict[str, Any]:
    """Let the chosen ranker learn from fresh and from hourly counters, and compare both."""
    models, replay = three_rankers(store)
    with loaded(store, SETTINGS_DAY - DAY, SETTINGS_DAY + DAY) as con:
        told = cases.draw(con, SETTINGS_DAY, percent=FRESH_PERCENT)
        replay += fresh.rank(con, chosen.SOURCES, models)
        return {
            "day": SETTINGS_DAY.date().isoformat(),
            "ranker": {"kind": chosen.RANKER, "settings": asdict(chosen.RANKER_SETTINGS)},
            "cases": told,
            "percent_of_the_readers": FRESH_PERCENT,
            "events_too_late_for_the_job": replay.late,
            "values_of_the_job_compared_with_sql": replay.compared,
            "comparison": compare(con, fresh.SIDES),
            "by_age_of_the_liked_post": fresh.by_age(con, fresh.SIDES),
        }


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
