import hashlib
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest

from live_ranking.events import HOUR_US, Event, HourUnavailable, SourceBusy, SourceError, to_us
from live_ranking.sources import archive as a
from tests.helpers import START, post, tid
from tests.segments import encode_segment

T = to_us(START)
KEY = "test-key"
# How a host may name the version of a file: by the checksum in it, by a tag of its own, or not at all.
TAGS = ("checksum", "opaque", "weak", "none")


def spread(first: int, count: int, start_us: int, step_us: int) -> list[Event]:
    return [
        post(first + n, start_us + n * step_us, "did:a", tid(start_us + n), f"text {first + n}")
        for n in range(count)
    ]


class Host:
    """An archive host in memory, with range requests, version tags and planned faults."""

    def __init__(self, *segments: list[Event]) -> None:
        self.files = {
            f"seg_{n}.jss": (encode_segment(events, checksum=n + 1), events)
            for n, events in enumerate(segments)
        }
        self.sleeps: list[float] = []
        self.requests: list[httpx.Request] = []
        self.faults: list[Callable[[httpx.Request], httpx.Response | None]] = []
        self.page = 2
        self.tags = TAGS[0]
        self.headers: dict[str, str] = {}

    def source(self, key: str = KEY, **options: Any) -> a.ArchiveSource:
        transport = httpx.MockTransport(self.handle)
        return a.ArchiveSource("archive.test", key, transport=transport, sleep=self.sleeps.append, **options)

    def rewrite(self, name: str, events: list[Event], checksum: int) -> None:
        self.files[name] = (encode_segment(events, checksum=checksum, per_block=3), events)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert len(self.requests) < 2000, "the client does not stop asking"
        if request.headers.get("Authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"error": "invalid bearer credential"})
        if self.faults and (answer := self.faults.pop(0)(request)):
            return answer
        answer = self.answer(request)
        answer.headers.update(self.headers)
        return answer

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("listSegments"):
            at = int(request.url.params.get("cursor", 0))
            names = list(self.files)[at : at + self.page]
            listed = [
                {
                    "name": name,
                    "checksum": self.checksum(name),
                    "minWitnessedAt": min(e.seen_us for e in self.files[name][1]),
                    "maxWitnessedAt": max(e.seen_us for e in self.files[name][1]),
                    "sizeBytes": len(self.files[name][0]),
                    "eventCount": len(self.files[name][1]),
                }
                for name in names
            ]
            more = {"cursor": str(at + self.page)} if at + self.page < len(self.files) else {}
            return httpx.Response(200, json={"segments": listed, **more})
        name = request.url.params["name"]
        if name not in self.files:
            return httpx.Response(404, json={"error": "SegmentNotFound"})
        data, tag = self.files[name][0], self.tag(name)
        headers = {"ETag": tag} if tag else {}
        assert not request.headers.get("If-Range", "").startswith("W/"), "If-Range needs a strong tag"
        if request.headers.get("If-Range", tag) != tag:
            return httpx.Response(200, content=data, headers=headers)
        first, last = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        if first >= len(data):
            return httpx.Response(416)
        last = min(last, len(data) - 1)
        headers["Content-Range"] = f"bytes {first}-{last}/{len(data)}"
        return httpx.Response(206, stream=httpx.ByteStream(data[first : last + 1]), headers=headers)

    def checksum(self, name: str) -> str:
        return f"{int.from_bytes(self.files[name][0][4:12], 'little'):016x}"

    def tag(self, name: str) -> str | None:
        own = hashlib.sha256(self.files[name][0]).hexdigest()[:16]
        return {"checksum": f'"{self.checksum(name)}"', "opaque": f'"{own}"', "weak": f'W/"{own}"'}.get(
            self.tags
        )


@pytest.fixture
def host() -> Host:
    """Three segments of 40 minutes each: hour 0 spans the first two, hour 1 the last two."""
    step = HOUR_US // 60
    return Host(
        *(
            spread(1 + 40 * n, 41, T + n * 40 * step, step)
            if n == 2
            else spread(1 + 40 * n, 40, T + n * 40 * step, step)
            for n in range(3)
        )
    )


@pytest.fixture(params=TAGS)
def any_host(host: Host, request: pytest.FixtureRequest) -> Host:
    host.tags = request.param
    return host


def seqs(source: a.ArchiveSource, hour: int = 0) -> list[int]:
    return [event.seq for event in source.events(T + hour * HOUR_US, T + (hour + 1) * HOUR_US)]


def test_reads_exactly_one_hour_across_segments(any_host: Host) -> None:
    source = any_host.source()
    assert seqs(source) == list(range(1, 61))
    assert seqs(source, 1) == list(range(61, 121))


def test_downloads_only_the_blocks_it_needs(host: Host) -> None:
    source = host.source()
    seqs(source, 1)
    whole = sum(len(data) for data, _ in host.files.values())
    segments = sum(
        int(r.headers["Range"].removeprefix("bytes=").split("-")[1])
        - int(r.headers["Range"].removeprefix("bytes=").split("-")[0])
        + 1
        for r in host.requests
        if "Range" in r.headers
    )
    assert segments < 0.8 * whole


def test_the_segment_list_and_indexes_are_read_once(host: Host) -> None:
    source = host.source()
    seqs(source)
    listed = sum(r.url.path.endswith("listSegments") for r in host.requests)
    seqs(source)
    assert sum(r.url.path.endswith("listSegments") for r in host.requests) == listed == 2


def test_a_long_backfill_does_not_keep_every_index() -> None:
    step = HOUR_US // 4
    host = Host(*(spread(1 + 4 * n, 4, T + n * HOUR_US, step) for n in range(20)))
    source = host.source()
    found = [seq for hour in range(19) for seq in seqs(source, hour)]
    assert found == list(range(1, 77))
    assert len(source._indexes) <= a.KEPT_INDEXES


def test_hours_outside_the_archive_are_unavailable(host: Host) -> None:
    with pytest.raises(HourUnavailable, match="starts after"):
        seqs(host.source(), -1)
    with pytest.raises(HourUnavailable, match="does not reach"):
        seqs(host.source(), 2)


def test_an_interrupted_download_resumes_where_it_stopped(host: Host) -> None:
    def cut(request: httpx.Request) -> httpx.Response | None:
        if "Range" not in request.headers:
            host.faults.insert(0, cut)
            return None
        full = host.answer(request)

        def body() -> object:
            yield full.read()[:100]
            raise httpx.ReadError("connection reset")

        return httpx.Response(206, content=body(), headers=full.headers)  # type: ignore[arg-type]

    host.faults = [cut]
    assert seqs(host.source()) == list(range(1, 61))
    first, second = [r.headers for r in host.requests if "Range" in r.headers][:2]
    assert (first["Range"], first.get("If-Range")) == ("bytes=0-255", None)
    assert (second["Range"], second.get("If-Range")) == ("bytes=100-255", host.tag("seg_0.jss"))
    assert len(host.sleeps) == 1


@pytest.mark.parametrize("size", [50, 0])
def test_an_answer_that_ends_early_is_continued_unless_nothing_arrives(host: Host, size: int) -> None:
    full = host.answer

    def shortened(request: httpx.Request) -> httpx.Response:
        answer = full(request)
        if "Range" not in request.headers:
            return answer
        return httpx.Response(206, stream=httpx.ByteStream(answer.read()[:size]), headers=answer.headers)

    host.answer = shortened  # type: ignore[method-assign]
    if size:
        assert seqs(host.source()) == list(range(1, 61))
    else:
        with pytest.raises(SourceError, match="failed 6 times"):
            seqs(host.source())


def test_waits_for_the_quota_as_long_as_the_host_asks(host: Host) -> None:
    refuse = httpx.Response(429, headers={"Retry-After": "17"}, json={"error": "byte limit exceeded"})
    host.faults = [lambda _: refuse, lambda _: None, lambda _: None, lambda _: refuse]
    source = host.source()
    assert seqs(source) == list(range(1, 61))
    assert host.sleeps == [17.0, 17.0]
    assert (source.quota_waits, source.quota_wait_s, source.requests) == (2, 34.0, len(host.requests))


def test_gives_up_when_the_quota_never_returns(host: Host) -> None:
    source = host.source()
    host.faults = [lambda _: None] * 2 + [lambda _: httpx.Response(429, headers={"Retry-After": "9999"})] * 50
    with pytest.raises(SourceBusy, match="quota"):
        seqs(source)
    assert sum(host.sleeps) <= a.MAX_QUOTA_WAIT_S


def test_waits_only_as_long_as_the_caller_can(host: Host) -> None:
    source = host.source(patience_s=20)
    host.faults = [lambda _: httpx.Response(429, headers={"Retry-After": "15"})] * 2
    with pytest.raises(SourceBusy):
        seqs(source)
    assert host.sleeps == [15.0]


def test_reports_the_quota_that_the_host_names(host: Host) -> None:
    named = {"burst-bytes": "1000000000", "refill-bytes": "120000000", "refill-period-seconds": "60"}
    host.headers = {f"headwind-quota-{name}": value for name, value in named.items()}
    source = host.source()
    assert source.quota is None
    seqs(source)
    assert source.quota == a.Quota(1_000_000_000, 2_000_000.0)


def test_plans_a_download_without_starting_it(host: Host) -> None:
    source, sizes = host.source(), [len(data) for data, _ in host.files.values()]
    plan = source.plan([START, START + timedelta(days=400)])
    assert (plan.hours, plan.missing_from_archive) == (2, 1)
    # The first hour takes the first file and half of the second one.
    assert plan.events == pytest.approx(60, abs=2)
    assert plan.download_bytes == pytest.approx(sizes[0] + sizes[1] / 2, rel=0.05)
    assert all(request.url.path.endswith("listSegments") for request in host.requests)


def test_server_errors_are_retried_a_bounded_number_of_times(host: Host) -> None:
    host.faults = [lambda _: httpx.Response(503)] * 3
    assert seqs(host.source()) == list(range(1, 61))
    host.faults = [lambda _: httpx.Response(503)] * 100
    with pytest.raises(SourceError, match="failed 6 times"):
        seqs(host.source())


@pytest.mark.parametrize("last_read", [40, 44])
def test_a_segment_rewritten_while_reading_is_read_again_without_repeats(
    any_host: Host, monkeypatch: pytest.MonkeyPatch, last_read: int
) -> None:
    """The host rewrites the second segment before its index is read, or between two of its blocks.

    In the rewritten file, one block holds events from both sides of the last one read.
    """
    monkeypatch.setattr(a, "PART_BYTES", 1)
    name, found = "seg_1.jss", []
    kept = [event for event in any_host.files[name][1] if event.seq not in (42, 43, 50)]
    for event in any_host.source().events(T, T + HOUR_US):
        found.append(event.seq)
        if event.seq == last_read:
            any_host.rewrite(name, kept, checksum=99)
    removed = {42, 43, 50} if last_read == 40 else {50}
    assert found == [n for n in range(1, 61) if n not in removed]


def test_a_new_version_is_noticed_even_when_the_host_cannot_be_asked_for_the_old_one(host: Host) -> None:
    host.tags = "weak"
    source, segment = host.source(), a.Segment("seg_0.jss", 0, 0)
    _, version = source._range(segment, None, 0, 256)
    host.rewrite(segment.name, host.files[segment.name][1], checksum=99)
    with pytest.raises(a._Rewritten, match="new version"):
        source._range(segment, version, 0, 256)


def test_a_host_that_ignores_ranges_is_an_error(host: Host) -> None:
    full = host.answer

    def whole(request: httpx.Request) -> httpx.Response:
        if "Range" not in request.headers:
            return full(request)
        return httpx.Response(200, content=host.files[request.url.params["name"]][0])

    host.answer = whole  # type: ignore[method-assign]
    with pytest.raises(SourceError, match="not the requested range"):
        seqs(host.source())


def test_an_index_kept_from_the_previous_hour_is_not_used_for_a_rewritten_segment(any_host: Host) -> None:
    source = any_host.source()
    seqs(source)
    kept = [event for event in any_host.files["seg_1.jss"][1] if event.seq != 70]
    any_host.rewrite("seg_1.jss", kept, checksum=99)
    assert seqs(source, 1) == [n for n in range(61, 121) if n != 70]


def test_a_segment_that_is_gone_is_looked_up_again(host: Host) -> None:
    source = host.source()
    seqs(source)
    host.files = {"new.jss" if name == "seg_2.jss" else name: file for name, file in host.files.items()}
    assert seqs(source, 1) == list(range(61, 121))


def test_a_segment_that_keeps_changing_is_an_error(host: Host) -> None:
    full = host.answer

    def moving(request: httpx.Request) -> httpx.Response:
        answer = full(request)
        if "Range" in request.headers:
            host.rewrite("seg_0.jss", host.files["seg_0.jss"][1], checksum=1000 + len(host.requests))
        return answer

    host.answer = moving  # type: ignore[method-assign]
    with pytest.raises(SourceError, match=f"could not be read in {a.MAX_READS} attempts"):
        seqs(host.source())
    assert len(host.sleeps) == a.MAX_READS - 1


def test_a_rejected_key_is_reported_without_showing_it(host: Host) -> None:
    with pytest.raises(SourceError, match="rejected the API key") as error:
        seqs(host.source("wrong-secret"))
    assert "wrong-secret" not in str(error.value)
    with pytest.raises(SourceError, match="needs an API key"):
        host.source("")


def redirecting(host: Host, download: Callable[[httpx.Request], httpx.Response]) -> a.ArchiveSource:
    """Redirect downloads to a second host, as the public archive does."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.test":
            return download(request)
        if "Range" in request.headers:
            return httpx.Response(307, headers={"Location": str(request.url.copy_with(host="cdn.test"))})
        return host.handle(request)

    return a.ArchiveSource(
        "archive.test", KEY, transport=httpx.MockTransport(handle), sleep=host.sleeps.append
    )


def test_downloads_follow_a_redirect_without_the_key(host: Host) -> None:
    host.tags, seen = "opaque", []

    def download(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return host.answer(request)

    assert seqs(redirecting(host, download)) == list(range(1, 61))
    assert seen
    assert not any("Authorization" in request.headers for request in seen)


def test_a_refusal_after_a_redirect_does_not_blame_the_key(host: Host) -> None:
    with pytest.raises(SourceError, match="download host refused"):
        seqs(redirecting(host, lambda _: httpx.Response(403)))


def test_unexpected_answers_are_errors(host: Host) -> None:
    host.faults = [lambda _: httpx.Response(200, content=json.dumps({"segments": [{"name": "x"}]}))]
    with pytest.raises(SourceError, match="unexpected shape"):
        seqs(host.source())
    host.faults = [lambda _: httpx.Response(400, json={"error": "InvalidRequest"})]
    with pytest.raises(SourceError, match="HTTP 400"):
        seqs(host.source())
