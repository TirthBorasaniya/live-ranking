"""Runs the Flink job over the same tables that ``batch`` reads.

"mvn -f streaming package" builds the job.
"""

import json
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import duckdb

from live_ranking.features.definitions import Definitions

FOLDER: Final = Path(__file__).parents[3] / "streaming" / "target"
MISSING: Final = "\\N"
REQUEST: Final = "?"


class JobFailed(Exception):
    """The job could not run, stopped with an error, or did not answer every request once."""


@dataclass(frozen=True, slots=True)
class Job:
    """One run of the job, with its files in ``work``. A packed input takes a third of the space."""

    work: Path
    folder: Path = FOLDER
    memory: str = "2g"
    parallelism: int = 2
    packed: bool = False

    @property
    def input(self) -> Path:
        # Flink unpacks a file by its name.
        return self.work / ("input.tsv.gz" if self.packed else "input.tsv")

    @property
    def answers(self) -> Path:
        return self.work / "output" / "answers"

    def command(self, **options: object) -> list[str]:
        java = Path(os.environ["JAVA_HOME"]) / "bin" / "java" if "JAVA_HOME" in os.environ else "java"
        settings: Mapping[str, object] = {
            "plan": self.work / "plan.json",
            "input": self.input,
            "output": self.work / "output",
            "parallelism": self.parallelism,
            **options,
        }
        return [
            str(java), f"-Xmx{self.memory}", f"-Djava.io.tmpdir={self.work}",
            "-Dorg.slf4j.simpleLogger.defaultLogLevel=warn", "-jar", str(self.folder / "streaming.jar"),
            *(
                word
                for name, value in settings.items()
                for word in (f"--{name.replace('_', '-')}", str(value))
            ),
        ]  # fmt: skip

    def run(self, **options: object) -> None:
        jar, project = self.folder / "streaming.jar", self.folder.parent
        code = [project / "pom.xml", *(project / "src" / "main").rglob("*.java")]
        if not jar.exists() or jar.stat().st_mtime < max(file.stat().st_mtime for file in code):
            raise JobFailed('the job was not built from this code. Run "mvn -f streaming package"')
        try:
            run = subprocess.run(self.command(**options), capture_output=True, text=True)  # noqa: S603
        except FileNotFoundError:
            raise JobFailed("Java is not installed, or JAVA_HOME is wrong") from None
        if run.returncode:
            raise JobFailed(run.stderr[-3000:])


def compute(
    con: duckdb.DuckDBPyConnection,
    definitions: Definitions,
    job: Job,
    *,
    events: str = "events",
    requests: str = "requests",
    into: str = "streamed",
    shuffle_ms: int = 0,
    **options: object,
) -> int:
    """Create the table ``into``, as ``batch.compute`` does. Returns how many lines came too late.

    With ``shuffle_ms``, every line is delivered up to that much later than its time, in a random order.
    ``options`` are those of the job.
    """
    write(con, definitions, job, events=events, requests=requests, shuffle_ms=shuffle_ms)
    job.run(disorder_ms=shuffle_ms, **options)
    read(con, definitions, job, requests=requests, into=into)
    return late(job)


def write(
    con: duckdb.DuckDBPyConnection,
    definitions: Definitions,
    job: Job,
    *,
    events: str = "events",
    requests: str = "requests",
    shuffle_ms: int = 0,
) -> None:
    """Write the plan and one line for each event and request, in the order in which they are delivered.

    Keys of events that no request asks for are left out, and so are events without any other key. The job
    would keep totals for them that nobody reads.
    """
    job.work.mkdir(parents=True, exist_ok=True)
    (job.work / "plan.json").write_text(json.dumps(definitions.plan()))
    keys, values = ", ".join(definitions.keys), definitions.values
    for name in (events, requests):
        # A tab or a line break inside a key would shift the columns.
        kinds = con.execute(f"DESCRIBE SELECT {keys} FROM {name}").fetchall()
        unsafe = [f"regexp_matches({key}, '[\t\n\r]')" for key, kind, *_ in kinds if kind == "VARCHAR"]
        if unsafe and _one(con, f"SELECT count(*) FROM {name} WHERE {' OR '.join(unsafe)}"):
            raise ValueError(f"a key in {name} holds a tab or a line break")
    asked = ", ".join(
        f"CASE WHEN {key} IN (SELECT {key} FROM {requests}) THEN {key} END AS {key}"
        for key in definitions.keys
    )
    needed = " OR ".join(
        " AND ".join([f"event = '{group.event}'", *(f"{key} IS NOT NULL" for key in group.per)])
        for group in definitions.groups
    )
    delay_us = f"hash(time_us, event, mark, {keys}) % {shuffle_ms * 1000 + 1}"
    con.execute(
        f"""COPY (
            SELECT * FROM (
                SELECT time_us, event, sign::BIGINT AS mark, counted_us, {", ".join([keys, *values])}
                FROM (SELECT * REPLACE ({asked}) FROM {events}) WHERE {needed}
                UNION ALL
                SELECT time_us, '{REQUEST}', id, 0, {", ".join([keys, *("NULL" for _ in values)])}
                FROM {requests}
            ) ORDER BY time_us + {delay_us}, event <> '{REQUEST}'
        ) TO '{job.input}'
        (FORMAT csv, DELIMITER '\t', HEADER false, NULLSTR '{MISSING}', QUOTE '', ESCAPE '',
         COMPRESSION {"gzip" if job.packed else "none"})"""
    ).fetchall()


def read(
    con: duckdb.DuckDBPyConnection,
    definitions: Definitions,
    job: Job,
    *,
    requests: str = "requests",
    into: str = "streamed",
) -> None:
    """Load the answers into the table ``into``. Every request must have one answer from every group."""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _answers AS
        SELECT parts[1]::BIGINT AS id, parts[2]::INTEGER AS number, parts FROM (
            SELECT string_split(line, '\t') AS parts
            FROM read_csv('{job.answers}/*/part-*', columns = {{'line': 'VARCHAR'}}, delim = '\x01',
                header = false, quote = '', escape = '', auto_detect = false)
        )""").fetchall()
    asked = _one(con, f"SELECT count(*) FROM {requests}")
    columns, joins = ["r.id"], [f"{requests} r"]
    for number, group in enumerate(definitions.groups):
        found = con.execute(
            f"SELECT count(*), count(DISTINCT id) FROM _answers WHERE number = {number}"
        ).fetchall()[0]
        if found != (asked, asked):
            raise JobFailed(
                f"{asked} requests got {found[0]} answers for {found[1]} requests from group {number}"
            )
        joins.append(
            f"JOIN (SELECT id, parts FROM _answers WHERE number = {number}) g{number} ON g{number}.id = r.id"
        )
        for place, feature in enumerate(group.features, start=3):
            kind = "BIGINT" if feature.whole else "DOUBLE"
            columns.append(f"nullif(g{number}.parts[{place}], '{MISSING}')::{kind} AS {feature.name}")
    order = {feature.name: place for place, feature in enumerate(definitions.features)}
    columns[1:] = sorted(columns[1:], key=lambda column: order[column.rsplit(" ", 1)[1]])
    con.execute(
        f"CREATE OR REPLACE TABLE {into} AS SELECT {', '.join(columns)} FROM {' '.join(joins)}"
    ).fetchall()
    con.execute("DROP TABLE _answers")


def late(job: Job) -> int:
    """How many lines came after the job had moved on."""
    return sum(file.read_bytes().count(b"\n") for file in (job.work / "output" / "late").glob("*/part-*"))


def _one(con: duckdb.DuckDBPyConnection, query: str) -> int:
    return int(con.execute(query).fetchall()[0][0])
