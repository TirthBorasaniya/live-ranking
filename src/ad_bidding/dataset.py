"""The iPinYou bidding logs: which files are used, how they are checked, and how they are stored.

The data is published at http://contest.ipinyou.com for non-commercial use. Its download server is gone, so
the files come from a copy on Kaggle. Each one is compared with the checksum in the dataset's own list.
"""

import hashlib
import json
import os
import shutil
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from pathlib import Path
from typing import Any, Final

import duckdb
import pyarrow as pa
import pyarrow.csv as pacsv

COPY: Final = "https://www.kaggle.com/api/v1/datasets/download/lastsummer/ipinyou/ipinyou.contest.dataset%2F"
# Checksum, size and name of each file.
_LIST: Final = Path(__file__).with_name("files.md5").read_text().splitlines()
FILES: Final = {name: (int(size), md5) for md5, size, name in map(str.split, _LIST)}
CAMPAIGNS: Final[dict[str, dict[str, Any]]] = json.loads(
    Path(__file__).with_name("campaigns.json").read_text()
)["campaigns"]
SEASONS: Final = {"2nd": 2, "3rd": 3}

# The columns of the logs, in their order.
_TEXT: Final = pa.string()
_NUMBER: Final = pa.int32()
_COLUMNS: Final = {
    "bid_id": _TEXT, "timestamp": _TEXT, "log_type": _TEXT, "viewer": _TEXT, "user_agent": _TEXT, "ip": _TEXT,
    "region": _TEXT, "city": _TEXT, "exchange": _TEXT, "site": _TEXT, "url": _TEXT, "anonymous_url": _TEXT,
    "slot": _TEXT, "width": _NUMBER, "height": _NUMBER, "visibility": _TEXT, "format": _TEXT,
    "floor_price": _NUMBER, "creative": _TEXT, "bid_price": _NUMBER, "price": _NUMBER, "landing_page": _TEXT,
    "campaign": _TEXT, "tags": _TEXT,
}  # fmt: skip
_TEST_COLUMNS: Final = _COLUMNS | {"clicks": _NUMBER, "conversions": _NUMBER}
_MISSING: Final = ["null", "Null", "NULL", "Na", "NA", ""]

# The logs use the local time of China, which has no summer time.
AHEAD_US: Final = 8 * 3_600_000_000
_TIME_US: Final = f"""
epoch_us(strptime(left(timestamp, 14), '%Y%m%d%H%M%S')) + right(timestamp, 3)::BIGINT * 1000 - {AHEAD_US}
"""

Counts = dict[str, dict[str, dict[str, int]]]


class DataProblem(Exception):
    """The files are missing or are not what they should be."""


def fetch(folder: Path, *, download: Callable[[str, Path], None] | None = None) -> int:
    """Download the files that are not in ``folder`` yet, and check all of them. Returns their total size."""

    def get(name: str) -> int:
        path = folder / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_suffix(".part")
            (download or _download)(COPY + name.replace("/", "%2F"), part)
            part.replace(path)
        if (path.stat().st_size, _md5(path)) != FILES[name]:
            raise DataProblem(f"{name} differs from the published file")
        return path.stat().st_size

    with ThreadPoolExecutor(4) as pool:
        return sum(pool.map(get, FILES))


def _download(url: str, path: Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as answer, path.open("wb") as file:  # noqa: S310
        shutil.copyfileobj(answer, file)


def _md5(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()


def store(raw: Path, folder: Path, names: Iterable[str] = FILES) -> Counts:
    """Turn the logs into Parquet files, without unpacking them on disk. Returns what was logged.

    ``training`` and ``test`` hold one row per ad that was shown. The user tags go to a folder of their own,
    because they give the clicks away. See ``leak``.
    """
    names = list(names)
    ads = [name for name in names if "/clk." not in name]
    clicks = [name for name in names if "/clk." in name]
    # Reading a day needs about 1 GB of memory.
    with ThreadPoolExecutor(3) as pool:
        parts = list(pool.map(lambda name: _store_file(raw, folder, name, clicks), ads))
    _drop_repeats(folder)
    counts: Counts = {}
    for kind, campaign, shown, clicked in chain.from_iterable(parts):
        entry = counts.setdefault(campaign, {}).setdefault(kind, {"ads": 0, "clicks": 0})
        entry["ads"] += shown
        entry["clicks"] += clicked
    return counts


def differences(counts: Counts) -> list[str]:
    """Compare what was logged with the published counts."""
    return [
        f"campaign {campaign}, {kind}: {counts.get(campaign, {}).get(kind)} instead of {published}"
        for campaign, facts in CAMPAIGNS.items()
        for kind, published in facts["published"].items()
        if counts.get(campaign, {}).get(kind) != published
    ]


def _store_file(raw: Path, folder: Path, name: str, clicks: list[str]) -> list[tuple[str, str, int, int]]:
    part, file = name.split("/")
    test = part.startswith("testing")
    season = SEASONS[part.removeprefix("testing").removeprefix("training")]
    con = duckdb.connect()
    try:
        con.execute("SET threads = 3")
        con.register("log", _read(raw / name, _TEST_COLUMNS if test else _COLUMNS))
        con.execute("CREATE TEMP TABLE click_log (bid_id VARCHAR, timestamp VARCHAR)")
        for click in clicks:
            # An ad can be clicked on a later day than it was shown. The test files name no click times.
            if click.startswith(part):
                con.register("part", _read(raw / click, _COLUMNS))
                con.execute("INSERT INTO click_log SELECT bid_id, timestamp FROM part")
        con.execute(f"""CREATE TEMP TABLE clicked AS
            SELECT bid_id, count(*)::INTEGER AS clicks, min({_TIME_US}) AS click_us
            FROM click_log GROUP BY bid_id""")
        kind, stem = "test" if test else "training", f"season{season}.{file.split('.')[-3]}"
        con.execute(f"CREATE TEMP TABLE logged AS SELECT *, {_TIME_US} AS time_us FROM log")
        clicked = "sum(clicks)" if test else "count(*) FILTER (bid_id IN (SELECT bid_id FROM clicked))"
        counts = con.execute(
            f"SELECT '{kind}', campaign, count(*), {clicked}::BIGINT FROM logged GROUP BY campaign"
        ).fetchall()
        # Some ads were logged twice, with a new user id. The first entry counts.
        con.execute("""CREATE TEMP TABLE shown AS SELECT * FROM logged
            QUALIFY row_number() OVER (PARTITION BY bid_id ORDER BY time_us, viewer) = 1""")
        for table, columns in (
            (kind, f"""bid_id, time_us, campaign, creative, viewer, user_agent, region, city, exchange,
                site, slot, width, height, visibility, format, floor_price, bid_price, price,
                coalesce({"s.clicks" if test else "c.clicks"}, 0) AS clicks, c.click_us"""),
            (f"tags/{kind}", "bid_id, tags"),
        ):  # fmt: skip
            out = folder / table / f"{stem}.parquet"
            out.parent.mkdir(parents=True, exist_ok=True)
            fresh = out.with_suffix(f".{os.getpid()}")
            con.execute(f"""COPY (
                SELECT {columns} FROM shown s LEFT JOIN clicked c USING (bid_id) ORDER BY time_us, bid_id
            ) TO '{fresh}' (FORMAT parquet, COMPRESSION zstd)""")
            fresh.replace(out)
        return counts
    finally:
        con.close()


def _drop_repeats(folder: Path) -> None:
    """Remove ads that were logged again after midnight, in the file of the next day."""
    files = f"read_parquet('{folder}/training/*.parquet', filename = true)"
    con = duckdb.connect()
    try:
        again = con.execute(f"""SELECT filename, list(bid_id) FROM (
                SELECT filename, bid_id FROM {files}
                WHERE bid_id IN (SELECT bid_id FROM {files} GROUP BY bid_id HAVING count(*) > 1)
                QUALIFY row_number() OVER (PARTITION BY bid_id ORDER BY time_us) > 1
            ) GROUP BY filename""").fetchall()
        for name, ads in again:
            for path in (Path(name), folder / "tags" / "training" / Path(name).name):
                fresh = path.with_suffix(f".{os.getpid()}")
                con.execute(
                    f"""COPY (SELECT * FROM read_parquet('{path}') WHERE NOT list_contains($ads, bid_id))
                    TO '{fresh}' (FORMAT parquet, COMPRESSION zstd)""",
                    {"ads": ads},
                )
                fresh.replace(path)
    finally:
        con.close()


def _read(path: Path, columns: dict[str, pa.DataType]) -> pacsv.CSVStreamingReader:
    return pacsv.open_csv(
        pa.input_stream(str(path), compression="bz2"),
        pacsv.ReadOptions(column_names=list(columns), block_size=16 << 20),
        pacsv.ParseOptions(delimiter="\t", quote_char=False),
        pacsv.ConvertOptions(column_types=columns, null_values=_MISSING, strings_can_be_null=True),
    )


def open_training(folder: Path) -> duckdb.DuckDBPyConnection:
    """Return a connection with the view ``ads``: the ads of each campaign's training days."""
    if not (folder / "training").is_dir():
        raise DataProblem(f'{folder} holds no ads. Run "ad-bidding load" first')
    con = duckdb.connect()
    con.execute(f"CREATE VIEW ads AS {_days(folder, 'training')}")
    return con


def open_test(folder: Path) -> duckdb.DuckDBPyConnection:
    """Return the same connection with a second view, ``offered``: the ads of each campaign's test days.

    Only ``final.run`` may call this. The test days are read once, for the final test.
    """
    con = open_training(folder)
    con.execute(f"CREATE VIEW offered AS {_days(folder, 'test')}")
    every = con.execute(f"SELECT count(*) FROM read_parquet('{folder}/test/*.parquet')").fetchall()[0][0]
    if outside := every - con.execute("SELECT count(*) FROM offered").fetchall()[0][0]:
        raise DataProblem(f"{outside} ads of the test files are from other days than campaigns.json says")
    return con


def _days(folder: Path, part: str) -> str:
    """Return the query for the ads of a part, with local days and hours, on the days that belong to it."""
    days = ", ".join(
        f"('{campaign}', {facts['season']}, DATE '{facts[part][0]}', DATE '{facts[part][1]}')"
        for campaign, facts in CAMPAIGNS.items()
    )
    local = f"make_timestamp(a.time_us + {AHEAD_US})"
    return f"""SELECT a.*, d.season, a.clicks > 0 AS clicked, {local}::DATE AS day, hour({local}) AS hour
        FROM read_parquet('{folder}/{part}/*.parquet') a
        JOIN (VALUES {days}) AS d (campaign, season, first_day, last_day) USING (campaign)
        WHERE {local}::DATE BETWEEN d.first_day AND d.last_day"""
