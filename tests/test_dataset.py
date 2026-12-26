"""Loading the ad logs, on made-up ones in the same format."""

import hashlib
from datetime import date
from pathlib import Path

import duckdb
import pytest

from ad_bidding import dataset
from tests.ad_logs import ad, write_log

FIRST, SECOND, TEST = (
    "training2nd/imp.20130606.txt.bz2",
    "training2nd/imp.20130607.txt.bz2",
    "testing2nd/leaderboard.test.data.20130613_15.txt.bz2",
)
CLICKS = "training2nd/clk.20130607.txt.bz2"


@pytest.fixture
def raw(tmp_path: Path) -> Path:
    write_log(
        tmp_path / FIRST,
        [
            ad("a", "20130606000000123", tags="secret"),
            ad("b", "20130606235959000", site="null", exchange="Na", campaign="3358"),
            # Logged twice, a moment later and with a new user id.
            ad("c", "20130606120000500", "viewer-9"),
            ad("c", "20130606120000400", "viewer-2"),
        ],
    )
    write_log(tmp_path / SECOND, [ad("d", "20130607100000000")])
    write_log(
        tmp_path / CLICKS,
        [ad("b", "20130607000130000"), ad("b", "20130607000140000"), ad("c", "20130607090000000")],
    )
    write_log(
        tmp_path / TEST,
        [ad("t", "20130613100000000") | {"clicks": 2, "conversions": 0}],
        extra=("clicks", "conversions"),
    )
    return tmp_path


def rows(folder: Path, columns: str) -> list[tuple[object, ...]]:
    query = f"SELECT {columns} FROM '{folder}/*.parquet' ORDER BY bid_id"
    return duckdb.connect().execute(query).fetchall()


def test_ads_are_stored_once_with_their_clicks(raw: Path, tmp_path: Path) -> None:
    counts = dataset.store(raw, tmp_path / "ads", [FIRST, SECOND, CLICKS, TEST])
    midnight = 1370448000_000_000  # 6 June 2013 in China, which is 16:00 on the day before in UTC
    minute = 60_000_000
    assert rows(tmp_path / "ads/training", "bid_id, time_us, viewer, clicks, click_us") == [
        ("a", midnight + 123_000, "viewer-1", 0, None),
        ("b", midnight + 1440 * minute - 1_000_000, "viewer-1", 2, midnight + 1441 * minute + 30_000_000),
        ("c", midnight + 720 * minute + 400_000, "viewer-2", 1, midnight + 1980 * minute),
        ("d", midnight + 2040 * minute, "viewer-1", 0, None),
    ]
    assert rows(tmp_path / "ads/training", "site, exchange")[1] == (None, None), "missing values are empty"
    assert rows(tmp_path / "ads/test", "bid_id, clicks, click_us") == [("t", 2, None)]
    # The published counts include the repeated entry, and count a clicked ad once for each entry.
    assert counts["1458"] == {"training": {"ads": 4, "clicks": 2}, "test": {"ads": 1, "clicks": 2}}
    assert counts["3358"] == {"training": {"ads": 1, "clicks": 1}}
    assert len(dataset.differences(counts)) == 2 * len(dataset.CAMPAIGNS)


def test_an_ad_that_was_logged_again_after_midnight_is_stored_once(tmp_path: Path) -> None:
    write_log(tmp_path / FIRST, [ad("a", "20130606233512288", "viewer-1"), ad("b", "20130606100000000")])
    write_log(tmp_path / SECOND, [ad("a", "20130607000512285", "viewer-2"), ad("c", "20130607100000000")])
    counts = dataset.store(tmp_path, tmp_path / "ads", [FIRST, SECOND])
    assert rows(tmp_path / "ads/training", "bid_id, viewer") == [
        ("a", "viewer-1"),
        ("b", "viewer-1"),
        ("c", "viewer-1"),
    ]
    assert rows(tmp_path / "ads/tags/training", "bid_id") == [("a",), ("b",), ("c",)]
    assert counts["1458"]["training"]["ads"] == 4, "the published counts include both entries"


def test_the_ads_carry_no_user_tags(raw: Path, tmp_path: Path) -> None:
    dataset.store(raw, tmp_path / "ads", [FIRST, TEST])
    for kind in ("training", "test"):
        stored = duckdb.connect().execute(f"SELECT * FROM '{tmp_path}/ads/{kind}/*.parquet'")
        assert "tags" not in [column[0] for column in stored.description or ()]
    assert rows(tmp_path / "ads/tags/training", "bid_id, tags")[0] == ("a", "secret")


def test_training_never_reaches_the_test_days(tmp_path: Path) -> None:
    write_log(
        tmp_path / "training3rd/imp.20131023.txt.bz2",
        [ad("early", "20131022235959999", campaign="2821"), ad("late", "20131023000000000", campaign="2821")],
    )
    dataset.store(tmp_path, tmp_path / "ads", ["training3rd/imp.20131023.txt.bz2"])
    with dataset.open_training(tmp_path / "ads") as con:
        assert con.execute("SELECT bid_id, day, hour FROM ads").fetchall() == [
            ("early", date(2013, 10, 22), 23)
        ]
    for facts in dataset.CAMPAIGNS.values():
        assert facts["training"][0] <= facts["training"][1] < facts["test"][0] <= facts["test"][1]


def test_a_missing_folder_is_explained(tmp_path: Path) -> None:
    with pytest.raises(dataset.DataProblem, match="ad-bidding load"):
        dataset.open_training(tmp_path)


def test_files_are_downloaded_once_and_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    content = b"content"
    md5 = hashlib.md5(content).hexdigest()
    monkeypatch.setattr(dataset, "FILES", {"a/b.bz2": (len(content), md5)})
    asked: list[str] = []

    def download(url: str, path: Path) -> None:
        asked.append(url)
        path.write_bytes(content)

    assert dataset.fetch(tmp_path, download=download) == len(content)
    assert dataset.fetch(tmp_path, download=download) == len(content)
    assert asked == [dataset.COPY + "a%2Fb.bz2"]
    (tmp_path / "a/b.bz2").write_bytes(b"CONTENT")
    with pytest.raises(dataset.DataProblem, match="differs from the published file"):
        dataset.fetch(tmp_path, download=download)
