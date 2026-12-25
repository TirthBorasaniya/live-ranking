from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import orjson
import pytest
import zstandard
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from live_ranking.events import HOUR_US, Event, HourUnavailable, SourceError, parse_time_us, to_us
from live_ranking.sources import live
from tests.helpers import START, iso, tid

T = to_us(START)
SAMPLES: list[bytes | bytearray | memoryview] = [
    orjson.dumps({"payload": {"seq": n, "did": f"did:plc:{n}", "text": "sample " * 5}}) for n in range(400)
]
DICTIONARY = zstandard.train_dictionary(4096, SAMPLES)
TYPE = "network.bsky.jetstream.subscribeEvents#"


def commit(seq: int, seen_us: int, **fields: Any) -> dict[str, Any]:
    record = {"text": f"text {seq}", "createdAt": iso(seen_us)}
    body = {"operation": "create", "collection": "app.bsky.feed.post", "rkey": tid(seen_us), "record": record}
    return {
        "$type": TYPE + "commit",
        "seq": seq,
        "did": "did:a",
        "time": "2001-01-01T00:00:00Z",
        "witnessedAt": iso(seen_us),
        **body,
        **fields,
    }


def frame(payload: dict[str, Any]) -> bytes:
    return zstandard.ZstdCompressor(dict_data=DICTIONARY).compress(
        orjson.dumps({"$type": "message", "payload": payload})
    )


class Server:
    """Replays events from a cursor the way the host does. ``script`` changes what each connection does."""

    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = payloads
        self.cursors: list[int] = []
        self.script: list[Callable[[list[bytes]], list[bytes | Exception]]] = []
        self.sleeps: list[float] = []
        self.dictionaries = 0
        self.closed = 0

    def source(self) -> live.LiveSource:
        return live.LiveSource(
            "live.test", connect=self.connect, dictionary=self.dictionary, sleep=self.sleeps.append
        )

    def dictionary(self, _host: str) -> bytes:
        self.dictionaries += 1
        return DICTIONARY.as_bytes()

    def connect(self, url: str) -> "Server.Connection":
        query = parse_qs(urlparse(url).query)
        assert query["kinds"] == ["commit", "account", "sync"]
        assert len(query["collections"]) == 3
        cursor = int(query["cursor"][0])
        self.cursors.append(cursor)
        by_time = cursor >= 10**15
        frames = [
            frame(p)
            for p in self.payloads
            if (parse_time_us(p["witnessedAt"]) or 0 if by_time else p["seq"]) >= cursor
        ]
        return Server.Connection(self, [*(self.script.pop(0)(frames) if self.script else frames)])

    class Connection:
        def __init__(self, server: "Server", frames: list[Any]) -> None:
            self.server, self.frames = server, frames

        def recv(self, timeout: float | None = None) -> bytes:
            item = self.frames.pop(0) if self.frames else TimeoutError()
            if isinstance(item, Exception):
                raise item
            assert isinstance(item, bytes)
            return item

        def close(self) -> None:
            self.server.closed += 1


@pytest.fixture
def server() -> Server:
    return Server([commit(n, T + (n - 5) * HOUR_US // 10) for n in range(1, 20)])


def read(server: Server) -> list[Event]:
    return list(server.source().events(T, T + HOUR_US))


def test_reads_exactly_one_hour_by_the_hosts_clock(server: Server) -> None:
    events = read(server)
    assert [event.seq for event in events] == list(range(5, 15))
    assert events[0].seen_us == T
    assert server.cursors == [T]
    assert server.closed == 1


def test_resumes_after_the_last_event_without_repeats(server: Server) -> None:
    server.script = [
        lambda f: [*f[:3], ConnectionClosedError(None, None)],
        lambda f: [*f[:4], TimeoutError()],
    ]
    assert [event.seq for event in read(server)] == list(range(5, 15))
    assert server.cursors == [T, 7, 10]
    assert server.closed == 3


def test_a_corrupt_frame_is_read_again(server: Server) -> None:
    server.script = [lambda f: [f[0], b"\x00garbage"]]
    assert [event.seq for event in read(server)] == list(range(5, 15))


def test_gives_up_after_repeated_failures_without_progress(server: Server) -> None:
    server.script = [lambda _: [ConnectionClosedError(None, None)]] * 50
    with pytest.raises(SourceError, match="6 times in a row"):
        read(server)
    assert len(server.cursors) == 6
    assert server.sleeps == sorted(server.sleeps)


def test_an_hour_that_is_too_old_is_unavailable(server: Server) -> None:
    server.script = [
        lambda f: [frame({"$type": TYPE + "info", "name": "OutdatedCursor", "message": "resumed at 5"}), *f]
    ]
    with pytest.raises(HourUnavailable):
        read(server)


def test_an_error_frame_means_reconnect(server: Server) -> None:
    slow = zstandard.ZstdCompressor(dict_data=DICTIONARY).compress(
        orjson.dumps({"$type": "error", "error": "ConsumerTooSlow"})
    )
    server.script = [lambda f: [f[0], slow]]
    assert [event.seq for event in read(server)] == list(range(5, 15))


def refusal(status: int, body: str) -> InvalidStatus:
    return InvalidStatus(Response(status, "", Headers(), body.encode()))


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, "CursorTooOld: floor is 9", HourUnavailable),
        (400, "InvalidRequest", SourceError),
        (403, "", SourceError),
    ],
)
def test_refusals_that_retrying_cannot_fix(
    server: Server, status: int, body: str, expected: type[Exception]
) -> None:
    def connect(_url: str) -> Any:
        raise refusal(status, body)

    source = live.LiveSource(
        "live.test", connect=connect, dictionary=server.dictionary, sleep=server.sleeps.append
    )
    with pytest.raises(expected):
        list(source.events(T, T + HOUR_US))
    assert server.sleeps == []


@pytest.mark.parametrize(
    ("status", "body", "dictionaries"), [(503, "", 1), (429, "", 1), (400, "UnknownZstdDictionary: use 7", 2)]
)
def test_refusals_that_pass(server: Server, status: int, body: str, dictionaries: int) -> None:
    answers: list[Exception | None] = [refusal(status, body), None]

    def connect(url: str) -> Any:
        if (error := answers.pop(0)) is not None:
            raise error
        return server.connect(url)

    source = live.LiveSource(
        "live.test", connect=connect, dictionary=server.dictionary, sleep=server.sleeps.append
    )
    assert len(list(source.events(T, T + HOUR_US))) == 10
    assert server.dictionaries == dictionaries


def test_account_and_sync_messages() -> None:
    base = {"seq": 9, "did": "did:a", "time": iso(T)}
    deleted = {"$type": TYPE + "account", **base, "account": {"active": False, "status": "deleted"}}
    assert live.parse_message({"payload": deleted}) == Event(
        9, T, "did:a", "account", active=False, status="deleted"
    )
    assert live.parse_message({"payload": {"$type": TYPE + "sync", **base, "sync": {}}}) == Event(
        9, T, "did:a", "sync"
    )


@pytest.mark.parametrize(
    "payload",
    [None, {"$type": TYPE + "commit"}, commit(1, T) | {"seq": "x"}, commit(1, T) | {"witnessedAt": "soon"}],
)
def test_messages_of_an_unknown_shape_are_errors(payload: object) -> None:
    with pytest.raises(SourceError):
        live.parse_message({"payload": payload})
