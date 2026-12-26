"""The scheduled jobs as Lambda calls them, on a local store and on a simulated S3."""

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest
from moto import mock_aws

from live_ranking.aws import jobs, settings
from live_ranking.events import Event, SourceError, to_us
from live_ranking.feed.check import MODERATION, PostCheck
from live_ranking.feed.history import History, Reaction
from live_ranking.feed.lists import Lists
from live_ranking.jobs import fill
from live_ranking.storage.store import HOUR, Store, floor_hour
from tests.helpers import START, FakeSource, account, delete, post, reaction, tid
from tests.simulated_aws import REGION, needs_port

H = 3_600_000_000
# Always twenty past the hour. An hour that ended less than two minutes ago is left for the next run.
NOW = floor_hour(datetime.now(UTC)) + timedelta(minutes=20)


class Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return NOW.astimezone(tz)


class Time:
    """The part of Lambda's context that the jobs use."""

    def get_remaining_time_in_millis(self) -> int:
        return 900_000


@pytest.fixture(params=["local", pytest.param("s3", marks=needs_port)])
def store_of_the_jobs(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], Store]]:
    """Set the jobs up as Terraform does, and return a way to open the store that they use."""

    def settle(bucket: str) -> None:
        values = {
            "BUCKET": bucket,
            "DATABASE": bucket.replace("-", "_"),
            "SECRETS": f"/{bucket}",
            "MAX_GB": "1",
            "DAYS": "0",
        }
        for name, value in values.items():
            monkeypatch.setenv(f"LIVE_RANKING_{name}", value)
        ssm = boto3.client("ssm", region_name=REGION)
        for name, value in (("reader-key", "k" * 48), ("jetstream-api-key", "archive-key")):
            ssm.put_parameter(Name=f"/{bucket}/{name}", Value=value, Type="SecureString")

    settings.secret.cache_clear()
    monkeypatch.setattr("live_ranking.jobs.LIVE_WINDOW", timedelta(hours=4))
    monkeypatch.setattr(jobs, "datetime", Clock)
    if request.param == "s3":
        bucket = request.getfixturevalue("bucket")
        settle(bucket)
        yield lambda: Store.on_aws(bucket, bucket.replace("-", "_"), REGION)
        return
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setattr(Store, "on_aws", lambda *_, **__: Store.local(tmp_path / "data"))
    with mock_aws():
        settle("local-test")
        yield lambda: Store.local(tmp_path / "data")


def recent(hours: int = 8) -> list[Event]:
    """Events of the last hours: in each one, a post with five likes, and the deletion of the post before."""
    first = floor_hour(NOW) - hours * HOUR
    events: list[Event] = []
    for n in range(hours):
        at, author = to_us(first) + n * H, f"did:plc:author{n}"
        events.append(post(len(events) + 1, at, author, tid(at), f"text {n}", langs=["en"]))
        for fan in range(5):
            moment, target = at + 10 + fan, (author, tid(at))
            events.append(reaction(len(events) + 1, moment, f"did:plc:fan{fan}", tid(moment), target))
        if n:
            events.append(delete(len(events) + 1, at + 100, f"did:plc:author{n - 1}", tid(at - H)))
    events.append(account(len(events) + 1, events[-1].seen_us + 1, "did:plc:reader", "deleted"))
    return events


def bluesky(request: httpx.Request) -> httpx.Response:
    uris = request.url.params.get_list("uris")
    posts = [{"uri": uri, "labels": [], "author": {"labels": []}} for uri in uris]
    return httpx.Response(200, json={"posts": posts}, headers={"atproto-content-labelers": MODERATION})


class Archive(FakeSource):
    """The archive, which notes the key that it was opened with."""

    bytes_read, quota_waits, quota = 0, 0, None
    keys: list[str]

    def __init__(self, _host: str, key: str, **_: Any) -> None:
        super().__init__(recent())
        self.keys.append(key)

    def close(self) -> None: ...


def test_the_jobs_work_together_from_the_first_hour_to_the_published_list(
    store_of_the_jobs: Callable[[], Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    events = recent()
    monkeypatch.setattr(jobs, "LiveSource", lambda _host: FakeSource(events))
    monkeypatch.setattr(jobs, "PostCheck", lambda: PostCheck(transport=httpx.MockTransport(bluesky)))
    monkeypatch.setattr(Archive, "keys", [], raising=False)
    monkeypatch.setattr(jobs, "ArchiveSource", Archive)

    assert jobs.collect({}, Time()) == {"job": "collect"}
    with store_of_the_jobs() as store:
        assert len(store.ledger()) == 3
        history = History(store.objects, b"k" * 48)
        for reader in ("did:plc:reader", "did:plc:other"):
            history.reacted(reader, START, [Reaction("seen", "at://a", "0" * 32)])

        assert jobs.rank({}, Time()) == {"job": "rank"}
        assert len(Lists(store.objects).current().entries) == 1, "all posts but the last one were deleted"

        assert jobs.purge({}, Time()) == {"job": "purge"}
        assert store.objects.folders("readers/") == [history.code("did:plc:other")]
        assert all(entry.purged_at for entry in store.ledger().values())
        assert store.table("posts").scan().to_arrow().num_rows == 1

        assert jobs.backfill({}, Time()) == {"job": "backfill"}
        assert Archive.keys == [], "nothing is missing, so the archive is not even opened"
        monkeypatch.setenv("LIVE_RANKING_DAYS", "1")
        with pytest.raises(jobs.JobFailed, match="unavailable"):
            jobs.backfill({}, Time())
        assert Archive.keys == ["archive-key"]
        assert {entry.source for entry in store.ledger().values()} == {"fake"}
        assert len(store.ledger()) >= 7, "the hours that the archive does have were stored"


def test_the_comparison_reads_a_recent_hour_from_the_other_host(
    store_of_the_jobs: Callable[[], Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    start = to_us(floor_hour(NOW) - 6 * HOUR)
    step = 5_000_000
    events = [post(n + 1, start + n * step, "did:plc:a", tid(start + n * step), "text") for n in range(700)]
    asked: list[str] = []

    def source(host: str) -> FakeSource:
        asked.append(host)
        return FakeSource(events)

    monkeypatch.setattr(jobs, "LiveSource", source)
    with pytest.raises(jobs.JobFailed, match="has not been collected"):
        jobs.compare({}, Time())
    with store_of_the_jobs() as store:
        fill(store, FakeSource(events), [floor_hour(NOW) - 6 * HOUR])
    assert jobs.compare({}, Time()) == {"job": "compare"}
    assert asked == ["jetstream.us-east.bsky.network"]
    events[:] = events[::2]
    with pytest.raises(jobs.JobFailed, match="differ"):
        jobs.compare({}, Time())


def test_a_job_that_could_not_do_its_work_counts_as_an_error(
    store_of_the_jobs: Callable[[], Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    hours = {event.seen_us // H * H for event in recent()}
    broken = {hour: SourceError("no answer") for hour in hours}
    monkeypatch.setattr(jobs, "LiveSource", lambda _host: FakeSource([], failing=broken))
    with pytest.raises(jobs.JobFailed):
        jobs.collect({}, Time())


def test_jobs_log_counts_and_no_account_ids(
    store_of_the_jobs: Callable[[], Store],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(jobs, "LiveSource", lambda _host: FakeSource(recent()))
    jobs.collect({}, Time())
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert lines[-1]["report"]["collected"] == 3
    assert "did:plc" not in json.dumps(lines)
