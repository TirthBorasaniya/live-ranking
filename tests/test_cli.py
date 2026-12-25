import json
from pathlib import Path
from typing import Any

import pytest

from live_ranking import cli
from live_ranking.events import HOUR_US, Event, SourceError, to_us
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, FakeSource, delete, post, reaction, tid

T = to_us(START)
STEP = HOUR_US // 400
EVENTS = [
    *(
        post(n + 1, T + n * STEP, f"did:plc:{n % 7}", tid(T + n * STEP), f"secret words {n}")
        for n in range(400)
    ),
    *(delete(500 + n, T + HOUR_US + n, f"did:plc:{n % 7}", tid(T + n * STEP)) for n in range(50)),
    reaction(600, T + HOUR_US + 60, "did:plc:1", tid(T + HOUR_US), ("did:plc:2", "k")),
]


class Shown(FakeSource):
    bytes_read, requests, quota_waits, quota_wait_s = 1_000_000, 7, 2, 34.4

    def __init__(self, events: list[Event]) -> None:
        super().__init__(events)

    def close(self) -> None: ...


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:
    monkeypatch.setattr(cli, "LiveSource", lambda _host: Shown(EVENTS))
    monkeypatch.setattr(cli, "ArchiveSource", lambda _host, _key: Shown(EVENTS))
    monkeypatch.delenv(cli.KEY_VARIABLE, raising=False)

    def call(*argv: str) -> tuple[int, dict[str, Any], str]:
        code = cli.main(["--data-dir", str(tmp_path / "data"), *argv])
        output = capsys.readouterr()
        assert "secret words" not in output.out + output.err
        assert "did:plc" not in output.out + output.err
        return code, json.loads(output.out) if output.out else {}, output.err

    return call


HOURS = ["--hour", START.isoformat(), "--hour", (START + HOUR).isoformat()]


def test_collect_purge_and_status(run: Any, tmp_path: Path) -> None:
    code, collected, log = run("collect", *HOURS)
    assert (code, collected["collected_hours"], collected["hours_left"]) == (0, 2, 0)
    assert all(json.loads(line)["event"] for line in log.splitlines())
    code, purged, _ = run("purge", "--all", "--grace-minutes", "-1")
    assert (code, purged["rows_removed"], purged["hours"]) == (0, {"posts": 50}, 2)
    code, status, _ = run("status")
    assert (code, status["complete_hours"], status["missing_between"], status["never_purged"]) == (0, 2, 0, 0)
    assert status["rows_collected"]["posts"] == 400
    with Store.local(tmp_path / "data") as store:
        assert store.table("posts").scan().to_arrow().num_rows == 350


def test_backfill_needs_a_key(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    code, _, log = run("backfill", *HOURS)
    assert code == 1
    assert "JETSTREAM_API_KEY" in log
    monkeypatch.setenv(cli.KEY_VARIABLE, "key")
    code, report, _ = run("backfill", *HOURS, "--max-hours", "1")
    assert (code, report["collected_hours"], report["hours_left"]) == (0, 1, 1)
    assert (report["archive_requests"], report["quota_waits"], report["quota_wait_seconds"]) == (7, 2, 34)
    code, compared, _ = run("verify", "--hour", START.isoformat(), "--against", "archive")
    assert (code, compared["matches"], compared["archive_requests"]) == (0, True, 7)


def test_an_hour_that_failed_is_reported_and_the_run_counts_as_incomplete(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = Shown(EVENTS)
    broken.failing = {T: SourceError("damaged")}
    monkeypatch.setattr(cli, "LiveSource", lambda _host: broken)
    code, report, log = run("collect", *HOURS)
    assert (code, report["collected_hours"], report["failed_hours"]) == (1, 1, [START.isoformat()])
    assert "damaged" in log


def test_verify_finds_records_that_one_side_lacks(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    run("collect", *HOURS)
    code, same, _ = run("verify", "--hour", START.isoformat())
    assert (code, same["difference"], same["matches"]) == (0, 0.0, True)
    # Left out on both sides: the 50 deleted posts, which include the first two minutes, and the last two.
    assert same["stored"] == same["other"] == 400 - 50 - 13
    code, part, _ = run("verify", "--hour", START.isoformat(), "--minutes", "30")
    assert (code, part["matches"]) == (0, True)
    assert part["stored"] == part["other"] == 137
    fewer = [event for event in EVENTS if event.seq % 10]
    monkeypatch.setattr(cli, "LiveSource", lambda _host: Shown(fewer))
    code, different, _ = run("verify", "--hour", START.isoformat())
    assert (code, different["matches"], different["missing_here"]) == (1, False, 0)
    assert different["missing_there"] > 30


def test_verify_needs_a_stored_hour(run: Any) -> None:
    code, _, log = run("verify", "--hour", START.isoformat())
    assert code == 1
    assert "has not been collected" in log


@pytest.mark.parametrize("hour", ["2026-11-03T10:30", "noon"])
def test_hours_must_be_whole(run: Any, hour: str) -> None:
    with pytest.raises(SystemExit):
        run("collect", "--hour", hour)


def test_the_size_limit_stops_a_run(run: Any) -> None:
    code, _, log = run("--max-gb", "0.00000001", "collect", *HOURS)
    assert code == 1
    assert "StorageFull" in log
