"""What a click model may know about an ad, and what it must not know yet."""

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from ad_bidding import clicks, dataset
from ad_bidding.clicks import Period
from tests.ad_logs import ad, write_log

PERIOD = Period("June", ("1458",), date(2013, 6, 8), date(2013, 6, 9))
CHROME = "Mozilla/5.0 (Windows NT 6.1) AppleWebKit/537.1 Chrome/21.0 Safari/537.1"


@pytest.fixture
def con(tmp_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    """Three days in June with 40 ads each, always on the same slot. The first ad of each day is clicked."""
    names = []
    for day in (6, 7, 8, 9):
        shown = [
            ad(
                f"{day}-{n}",
                f"201306{day:02}{n // 2:02}{30 * (n % 2):02}00000",
                f"viewer-{n}",
                user_agent=CHROME,
            )
            for n in range(40)
        ]
        if day == 8:
            shown.append(
                ad("other", "20130608120000000", campaign="3358", site="null", user_agent="iPhone; Safari")
            )
        # The last ad of 7 June is clicked after midnight.
        late = [shown[39] | {"timestamp": "20130608000500000"}] if day == 7 else []
        for kind, rows in (("imp", shown), ("clk", [shown[0], *late])):
            names.append(f"training2nd/{kind}.201306{day:02}.txt.bz2")
            write_log(tmp_path / names[-1], rows)
    dataset.store(tmp_path, tmp_path / "ads", names)
    with dataset.open_training(tmp_path / "ads") as con:
        clicks.prepare(con, [PERIOD])
        yield con


def measured(con: duckdb.DuckDBPyConnection, period: Period = PERIOD) -> list[dict[str, Any]]:
    table = pa.concat_tables(pa.table(rows) for rows in clicks.measured_rows(con, period))
    return sorted(table.to_pylist(), key=lambda row: row["time_us"])


def test_facts_are_plain_text(con: duckdb.DuckDBPyConnection) -> None:
    usual, other = measured(con)[0], measured(con, Period("x", ("3358",), PERIOD.first, PERIOD.last))[0]
    assert {name: usual[name] for name in clicks.FACTS} == {
        "campaign": "1458", "exchange": "1", "size": "300x250", "visibility": "FirstView", "format": "Fixed",
        "site": "site-1", "slot": "slot-1", "system": "windows 7", "browser": "chrome", "floor": "0",
    }  # fmt: skip
    assert (other["site"], other["system"], other["browser"]) == (None, "ios", "safari")


def test_a_model_learns_only_what_was_known_when_it_starts(con: duckdb.DuckDBPyConnection) -> None:
    _, happened, weight = clicks.learning_rows(con, PERIOD.first)
    assert happened.sum() == 2, "the click after midnight came too late"
    assert weight[happened == 1].tolist() == [1, 1]
    assert set(weight[happened == 0]) == {clicks.ONE_IN}
    _, happened, _ = clicks.learning_rows(con, date(2013, 6, 9))
    assert happened.sum() == 4
    assert clicks.learning_rows(con, date(2013, 6, 6))[0].num_rows == 0


def test_every_measured_ad_has_its_final_outcome(con: duckdb.DuckDBPyConnection) -> None:
    rows = measured(con)
    assert (len(rows), sum(row["happened"] for row in rows)) == (80, 2)
    late = measured(con, Period("x", ("1458",), date(2013, 6, 7), date(2013, 6, 7)))
    assert (len(late), sum(row["happened"] for row in late)) == (40, 2)
    assert [row["in_time"] for row in late if row["happened"]] == [1, 0], "clicked at once, and after 4 hours"


def test_counters_stand_still_from_the_first_measured_day(con: duckdb.DuckDBPyConnection) -> None:
    for row in measured(con):
        assert (row["site_ads"], row["slot_ads"]) == (80, 80)
        assert row["slot_rate"] == pytest.approx((2 + 2) / (80 + 3000)), "two clicks were known at midnight"


def test_counters_of_learned_ads_end_at_their_midnight(con: duckdb.DuckDBPyConnection) -> None:
    table, _, _ = clicks.learning_rows(con, PERIOD.first)
    counted = dict.fromkeys(table["site_ads"].to_pylist())
    assert list(counted) == [0, 40], "nothing on 6 June, and 40 ads on 7 June"


@pytest.mark.parametrize(
    ("agent", "system", "browser"),
    [
        ("Mozilla/4.0 (compatible; MSIE 8.0; Windows NT 5.1; Trident/4.0)", "windows xp", "ie 8"),
        ("Mozilla/5.0 (Windows NT 5.1) Chrome/21.0 Safari/537.1 SE 2.X MetaSr 1.0", "windows xp", "sogou"),
        ("Mozilla/5.0 (compatible; MSIE 10.0; Windows NT 6.2; Trident/6.0)", "windows 8", "ie"),
        ("Mozilla/5.0 (iPad; CPU OS 6_1 like Mac OS X) AppleWebKit/536.26 Safari/8536.25", "ios", "safari"),
        ("Mozilla/5.0 (Linux; U; Android 4.1.1; zh-cn) Mobile Safari/534.30", "android", "safari"),
        ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_8) Firefox/21.0", "mac", "firefox"),
        ("something new", "other", "other"),
    ],
)
def test_systems_and_browsers_are_named(agent: str, system: str, browser: str) -> None:
    columns = f"{clicks._named(clicks.SYSTEMS)}, {clicks._named(clicks.BROWSERS)}"
    found = duckdb.connect().execute(f"SELECT {columns} FROM (SELECT $agent AS user_agent)", {"agent": agent})
    assert found.fetchall() == [(system, browser)]
