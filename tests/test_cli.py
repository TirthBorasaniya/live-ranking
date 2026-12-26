import json
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from live_ranking import cli
from live_ranking.events import HOUR_US, Event, SourceError, to_us
from live_ranking.feed.check import MODERATION, PostCheck
from live_ranking.feed.history import History, Reaction
from live_ranking.objects import Folder
from live_ranking.sources.archive import Plan, Quota
from live_ranking.storage.store import HOUR, Store
from tests.flink import needs_job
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
    quota = Quota(1_000_000_000, 2_000_000.0)

    def __init__(self, events: list[Event]) -> None:
        super().__init__(events)

    def close(self) -> None: ...

    def plan(self, hours: list[datetime]) -> Plan:
        return Plan(len(hours), 0, 15_400_000_000, 123_456)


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


@needs_job
def test_both_feature_engines_are_compared_on_stored_hours(run: Any, tmp_path: Path) -> None:
    code, _, log = run("parity", "--start", START.isoformat(), "--hours", "2")
    assert code == 1
    assert "2 of these hours have not been collected" in log
    run("collect", *HOURS)
    code, result, _ = run("parity", "--start", START.isoformat(), "--hours", "2")
    assert (code, result["hours"], result["requests"], result["different"]) == (0, 2, 1, {})
    file = tmp_path / "result.json"
    code, _, log = run("--write", str(file), "parity", "--start", START.isoformat(), "--hours", "2")
    assert (code, file.exists()) == (1, False)
    assert "is not in the folder results" in log or "not a git repository" in log


def test_backfill_needs_a_key(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    code, _, log = run("backfill", *HOURS)
    assert code == 1
    assert "JETSTREAM_API_KEY" in log
    monkeypatch.setenv(cli.KEY_VARIABLE, "key")
    code, report, _ = run("backfill", *HOURS, "--max-hours", "1")
    assert (code, report["collected_hours"], report["hours_left"]) == (0, 1, 1)
    assert (report["archive_requests"], report["quota_waits"], report["quota_wait_seconds"]) == (7, 2, 34)
    code, plan, _ = run("backfill", *HOURS, "--dry-run")
    assert (code, plan["hours"], plan["gigabytes_to_download"]) == (0, 2, 15.4)
    assert plan["hours_needed_at_that_quota"] == 2.0
    assert run("status")[1]["complete_hours"] == 1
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


def test_rank_publishes_a_list_once_per_hour(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def bluesky(request: httpx.Request) -> httpx.Response:
        uris = request.url.params.get_list("uris")
        posts = [{"uri": uri, "labels": [], "author": {"labels": []}} for uri in uris]
        return httpx.Response(200, json={"posts": posts}, headers={"atproto-content-labelers": MODERATION})

    monkeypatch.setattr(cli, "PostCheck", lambda: PostCheck(transport=httpx.MockTransport(bluesky)))
    monkeypatch.setattr("live_ranking.feed.popular.MIN_LIKERS", 0)
    code, _, log = run("rank")
    assert (code, "no hour has been collected" in log) == (1, True)
    run("collect", *HOURS)
    code, _, log = run("rank")
    assert (code, "no post passed" in log) == (1, True), "nobody liked these posts"


def test_forget_needs_the_key_and_removes_a_reader(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _, log = run("forget", "did:web:reader.test")
    assert (code, cli.READER_KEY_VARIABLE in log) == (1, True)
    monkeypatch.setenv(cli.READER_KEY_VARIABLE, "k" * 48)
    files = Folder(tmp_path / "data")
    history = History(files, b"k" * 48)
    history.reacted("did:web:reader.test", START, [Reaction("seen", "at://a", "0" * 32)])
    assert run("forget", "did:web:reader.test")[1]["readers_forgotten"] == 1
    assert run("forget", "did:web:reader.test")[1]["readers_forgotten"] == 0
    assert files.folders("readers/") == []


def test_publish_and_withdraw_need_a_password_and_no_store(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Known:
        feed_uri = "at://operator/app.bsky.feed.generator/popular-now"

        def __init__(self, handle: str, password: str) -> None:
            assert (handle, password) == ("operator.test", "app-password")

        def close(self) -> None: ...

        def withdraw(self) -> None: ...

        def publish(self, hostname: str) -> str:
            return f"https://bsky.test/{hostname}"

    monkeypatch.setattr(cli, "Account", Known)
    monkeypatch.delenv(cli.PASSWORD_VARIABLE, raising=False)
    monkeypatch.delenv("LIVE_RANKING_DATA_DIR", raising=False)
    publish = ["publish", "--handle", "operator.test", "--service", "feed.test"]
    assert cli.main(publish) == 1
    assert cli.PASSWORD_VARIABLE in capsys.readouterr().err
    monkeypatch.setenv(cli.PASSWORD_VARIABLE, "app-password")
    assert cli.main(publish) == 0
    assert json.loads(capsys.readouterr().out)["feed"] == "https://bsky.test/feed.test"
    assert cli.main(["withdraw", "--handle", "operator.test"]) == 0
    assert "withdrawn" in capsys.readouterr().out
    assert cli.main(["status"]) == 1
    assert "--data-dir or --bucket" in capsys.readouterr().err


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
