"""The Flink job must give the same features as the batch engine, whatever happens to it."""

import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import pytest

from live_ranking.features import batch, parity, stream
from live_ranking.features.definitions import Definitions
from tests.flink import needs_job
from tests.plain_features import DEFINITIONS, history, tables

SHUFFLE_MS = 120_000
# The job reads the small test input within a blink. Its clock has to move in between, as in a long run.
OFTEN: dict[str, Any] = {"clock_every_ms": 1, "per_second": 20_000}


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    """Many random histories side by side. Each has its own keys, so one run of the job covers them all."""
    con = duckdb.connect()
    events: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []
    for seed in range(300):
        happened, asked = history(seed, 40, scene=f"{seed}-")
        events += happened
        requests += [request | {"id": len(requests) + n} for n, request in enumerate(asked)]
    tables(con, events, requests)
    batch.compute(con, DEFINITIONS)
    return con


@needs_job
@pytest.mark.parametrize(("shuffle_ms", "packed"), [(0, False), (SHUFFLE_MS, True)])
def test_both_engines_agree(
    con: duckdb.DuckDBPyConnection, tmp_path: Path, shuffle_ms: int, packed: bool
) -> None:
    job = stream.Job(tmp_path, packed=packed)
    late = stream.compute(con, DEFINITIONS, job, shuffle_ms=shuffle_ms, **OFTEN)
    assert late == 0
    result = parity.compare(con, DEFINITIONS)
    assert result == {"requests": 12_000, "features": 9, "values": 108_000, "different": {}}


@needs_job
def test_a_killed_job_continues_from_its_last_checkpoint(
    con: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    job, checkpoints = stream.Job(tmp_path), tmp_path / "checkpoints"
    stream.write(con, DEFINITIONS, job, shuffle_ms=SHUFFLE_MS)
    options = {"disorder_ms": SHUFFLE_MS, "checkpoints": checkpoints, "checkpoint_every_ms": 200} | OFTEN

    def last() -> Path | None:
        finished = {int(file.parent.name[4:]): file.parent for file in checkpoints.glob("*/chk-*/_metadata")}
        return finished[max(finished)] if finished else None

    def written() -> int:
        return sum(file.read_bytes().count(b"\n") for file in job.answers.glob("*/*"))

    def wait(reached: Callable[[], bool]) -> None:
        while run.poll() is None and not reached():
            time.sleep(0.02)

    log = tmp_path / "log"
    # At this speed the whole input takes half a minute, so that a busy machine has time to kill the job, too.
    slow = options | {"per_second": 1000}
    with log.open("w") as errors, subprocess.Popen(job.command(**slow), stderr=errors) as run:
        wait(lambda: written() > 3000)
        earlier = last()
        wait(lambda: last() not in (None, earlier))
        run.kill()
    assert run.returncode == -signal.SIGKILL, f"it ended before it was killed: {log.read_text()[-3000:]}"
    assert written() < 12_000 * len(DEFINITIONS.groups), "it had answered everything"

    # A job that starts again would stop at these lines. Only the checkpoint still knows what they said.
    file = tmp_path / "input.tsv"
    lines = file.read_text().splitlines()
    file.write_text("\n".join(["x" * len(line) for line in lines[:100]] + lines[100:]) + "\n")
    checkpoint = last()
    assert checkpoint
    job.run(resume=checkpoint, **options)
    stream.read(con, DEFINITIONS, job)
    assert parity.compare(con, DEFINITIONS)["different"] == {}


@needs_job
def test_what_comes_too_late_is_reported_and_still_answered(
    con: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    job = stream.Job(tmp_path)
    stream.write(con, DEFINITIONS, job, shuffle_ms=SHUFFLE_MS)
    job.run(disorder_ms=1000, **OFTEN)
    assert stream.late(job) > 0
    stream.read(con, DEFINITIONS, job)


@needs_job
def test_a_lost_or_repeated_answer_is_noticed(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    job = stream.Job(tmp_path)
    stream.compute(con, DEFINITIONS, job)
    part = next(job.answers.glob("*/part-*"))
    lines = part.read_text().splitlines(keepends=True)
    for damaged in (lines[1:], [*lines, lines[0]]):
        part.write_text("".join(damaged))
        with pytest.raises(stream.JobFailed, match="requests got"):
            stream.read(con, DEFINITIONS, job)


@needs_job
def test_an_error_of_the_job_is_passed_on(tmp_path: Path) -> None:
    with pytest.raises(stream.JobFailed, match=r"plan\.json"):
        stream.Job(tmp_path).run()


def test_a_job_that_is_older_than_its_code_does_not_run(tmp_path: Path) -> None:
    for name, changed in (
        ("target/streaming.jar", 1000),
        ("pom.xml", 1000),
        ("src/main/java/Job.java", 1001),
    ):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
        os.utime(file, (changed, changed))
    with pytest.raises(stream.JobFailed, match="was not built from this code"):
        stream.Job(tmp_path / "work", folder=tmp_path / "target").run()


def test_the_job_is_not_told_what_nobody_asks_for(tmp_path: Path) -> None:
    con, job = duckdb.connect(), stream.Job(tmp_path)
    happened = [("asked", "asked"), ("asked", "other"), ("other", "asked"), ("other", "other")]
    events = [
        {"event": "like", "time_us": time_us, "counted_us": time_us, "sign": 1, "post": post, "author": "a"}
        | {"reader": reader}
        for time_us, (post, reader) in enumerate(happened)
    ]
    tables(con, events, [{"id": 7, "time_us": 9, "post": "asked", "author": "a", "reader": "asked"}])
    stream.write(con, DEFINITIONS, job)
    keys = DEFINITIONS.keys
    told = [
        dict(zip(keys, line.split("\t")[4:], strict=False)) for line in job.input.read_text().splitlines()
    ]
    assert [(each["post"], each["reader"]) for each in told] == [
        ("asked", "asked"), ("asked", "\\N"), ("\\N", "asked"), ("asked", "asked"),
    ]  # fmt: skip


def test_a_key_that_would_shift_the_columns_is_refused(tmp_path: Path) -> None:
    con = duckdb.connect()
    tables(con, [], [{"id": 1, "time_us": 0, "post": "a\tb", "author": None, "reader": None}])
    with pytest.raises(ValueError, match="a tab or a line break"):
        stream.write(con, DEFINITIONS, stream.Job(tmp_path))


@pytest.mark.parametrize(
    ("row", "different"),
    [
        ("(1, 3, 1.5 + 1e-12)", []),
        ("(1, 3, 1.5 + 1e-6)", ["trend_10m"]),
        ("(1, 4, 1.5)", ["likes_10m"]),
        ("(1, NULL, NULL)", ["likes_10m", "trend_10m"]),
        ("(2, NULL, 0)", ["trend_10m"]),
        ("(2, 0, NULL)", ["likes_10m"]),
    ],
)
def test_the_comparison_sees_every_kind_of_difference(row: str, different: list[str]) -> None:
    count = {"name": "likes", "event": "like", "per": ["post"], "windows": {"10m": "5m"}, "combine": "count"}
    trend = count | {"name": "trend", "combine": "fading", "half_life": "5m"}
    con, kinds = duckdb.connect(), "(id BIGINT, likes_10m BIGINT, trend_10m DOUBLE)"
    for table in ("features", "streamed"):
        con.execute(f"CREATE TABLE {table} {kinds}")
        con.execute(f"INSERT INTO {table} VALUES (1, 3, 1.5), (2, NULL, NULL)")
    con.execute(f"DELETE FROM streamed WHERE id = {row[1]}")
    definitions = Definitions.parse({"feature": [count, trend]})
    with pytest.raises(ValueError, match="2 and 1 requests"):
        parity.compare(con, definitions)
    con.execute(f"INSERT INTO streamed VALUES {row}")
    result = parity.compare(con, definitions)
    assert result == {"requests": 2, "features": 2, "values": 4, "different": dict.fromkeys(different, 1)}


def test_a_check_without_requests_proves_nothing() -> None:
    con = duckdb.connect()
    tables(con, history(1, 40)[0], [])
    with pytest.raises(parity.Unproven, match="nothing to compare"):
        parity.check(con, DEFINITIONS)


@needs_job
def test_a_check_reports_what_it_compared() -> None:
    con = duckdb.connect()
    tables(con, *history(1, 40))
    result = parity.check(con, DEFINITIONS)
    assert (result["requests"], result["different"]) == (40, {})


@pytest.mark.parametrize(
    ("late", "damage", "message"),
    [
        (0, "UPDATE streamed SET likes_10m = 99 WHERE id = 7", "'likes_10m': 1"),
        (3, "SELECT 'nothing'", "3 lines came too late"),
    ],
)
def test_a_check_fails_if_anything_is_wrong(
    monkeypatch: pytest.MonkeyPatch, late: int, damage: str, message: str
) -> None:
    def compute(con: duckdb.DuckDBPyConnection, *_: Any, **__: Any) -> int:
        batch.compute(con, DEFINITIONS, into="streamed")
        con.execute(damage)
        return late

    monkeypatch.setattr(stream, "compute", compute)
    con = duckdb.connect()
    tables(con, *history(1, 40))
    with pytest.raises(parity.Unproven, match=message):
        parity.check(con, DEFINITIONS)
