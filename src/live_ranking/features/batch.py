"""Computes features with SQL, for any number of requests at once.

An event usually counts for the step in which it became known. Then the whole steps of a window can be added
up per key, and only the current step has to be looked at request by request. Events that arrive for an
earlier step, such as undone likes, are few and are compared with each request.
"""

from typing import Final

import duckdb

from live_ranking.features.definitions import Definitions, Feature

_KEYS: Final = """
CREATE OR REPLACE TEMP TABLE _keys AS
SELECT row_number() OVER () AS k, * FROM (SELECT DISTINCT {per} FROM {requests} WHERE {present})
"""
_ASKED: Final = """
CREATE OR REPLACE TEMP TABLE _asked AS SELECT id, k, time_us FROM {requests} JOIN _keys USING ({per})
"""
_SEEN: Final = """
CREATE OR REPLACE TEMP TABLE _seen AS
SELECT k, time_us, counted_us, sign{values} FROM {events} JOIN _keys USING ({per}) WHERE event = '{event}'
"""
_ADDED_UP: Final = """
CREATE OR REPLACE TEMP TABLE _value{number} AS
WITH asked AS (
    SELECT id, k, time_us, time_us // {step} AS now FROM _asked
), seen AS (
    SELECT k, time_us, time_us // {step} AS known, counted_us // {step} AS step, {amount} AS amount FROM _seen
), prompt AS (
    SELECT k, step, time_us, sum(amount) AS amount FROM seen WHERE step = known GROUP BY k, step, time_us
), so_far AS (
    SELECT k, step, time_us, sum(amount) OVER (PARTITION BY k, step ORDER BY time_us) AS amount FROM prompt
), whole AS (
    SELECT k, now, sum(amount * {weight}) AS amount
    FROM (SELECT DISTINCT k, now FROM asked)
    JOIN (SELECT k, step, sum(amount) AS amount FROM prompt GROUP BY k, step) USING (k)
    WHERE step >= now - {steps} AND step < now GROUP BY k, now
), belated AS (
    SELECT id, sum(amount * {weight}) AS amount
    FROM asked JOIN seen ON seen.k = asked.k AND seen.time_us < asked.time_us
    WHERE step < known AND step >= now - {steps} GROUP BY id
)
SELECT asked.id, coalesce(whole.amount, 0) + coalesce(so_far.amount, 0) + coalesce(belated.amount, 0) AS value
FROM asked
ASOF LEFT JOIN so_far ON so_far.k = asked.k AND so_far.step = asked.now AND so_far.time_us < asked.time_us
LEFT JOIN whole ON whole.k = asked.k AND whole.now = asked.now
LEFT JOIN belated ON belated.id = asked.id
"""
_SINCE: Final = """
CREATE OR REPLACE TEMP TABLE _value{number} AS
SELECT asked.id, CASE WHEN seen.time_us >= (asked.time_us // {step} - {steps}) * {step}
    THEN (asked.time_us - seen.time_us) / 1e6 END AS value
FROM _asked asked
ASOF LEFT JOIN (SELECT DISTINCT k, time_us FROM _seen WHERE sign > 0) seen
    ON seen.k = asked.k AND seen.time_us < asked.time_us
"""


def compute(
    con: duckdb.DuckDBPyConnection,
    definitions: Definitions,
    *,
    events: str = "events",
    requests: str = "requests",
    into: str = "features",
) -> None:
    """Create the table ``into`` with one row per request: its ``id`` and one column per feature."""
    columns, joins = ["r.id"], [f"{requests} r"]
    for group in definitions.groups:
        per = ", ".join(group.per)
        values = "".join(f", {value}" for value in sorted({f.value for f in group.features if f.value}))
        present = " AND ".join(f"{key} IS NOT NULL" for key in group.per)
        for statement in (_KEYS, _ASKED, _SEEN):
            _run(
                con,
                statement,
                per=per,
                present=present,
                requests=requests,
                events=events,
                event=group.event,
                values=values,
            )
        for feature in group.features:
            number = len(columns)
            _run(con, *_statement(feature), number=number, step=feature.step_us, steps=feature.steps)
            columns.append(f"{_column(feature, f'v{number}.value')} AS {feature.name}")
            joins.append(f"LEFT JOIN _value{number} v{number} ON v{number}.id = r.id")
    order = {feature.name: place for place, feature in enumerate(definitions.features)}
    columns[1:] = sorted(columns[1:], key=lambda column: order[column.rsplit(" ", 1)[1]])
    _run(con, f"CREATE OR REPLACE TABLE {into} AS SELECT {', '.join(columns)} FROM {' '.join(joins)}")
    for number in range(1, len(columns)):
        _run(con, f"DROP TABLE _value{number}")


def _statement(feature: Feature) -> tuple[str]:
    if feature.combine == "since":
        return (_SINCE,)
    amount = "sign" if feature.value is None else f"sign * {feature.value}"
    weights = f"CAST([{', '.join(map(repr, feature.weights))}] AS DOUBLE[])"
    weight = "1" if feature.whole else f"{weights}[now - step + 1]"
    return (_ADDED_UP.replace("{amount}", amount).replace("{weight}", weight),)


def _column(feature: Feature, value: str) -> str:
    column = value if feature.default is None else f"coalesce({value}, {feature.default})"
    return f"({column})::{'BIGINT' if feature.whole else 'DOUBLE'}"


def _run(con: duckdb.DuckDBPyConnection, statement: str, **names: object) -> None:
    # Without fetching the answer, DuckDB would run the statement only when the next one starts.
    con.execute(statement.format(**names) if names else statement).fetchall()
