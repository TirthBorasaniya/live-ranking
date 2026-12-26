"""Reads recent hours from the Jetstream live stream. Needs no API key and looks back 36 hours."""

import logging
import time
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any, Final, Protocol
from urllib.parse import urlencode

import orjson
import zstandard
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import connect as ws_connect
from websockets.typing import Subprotocol

from live_ranking.events import COLLECTIONS, Event, HourUnavailable, SourceError, parse_time_us
from live_ranking.sources.retry import ATTEMPTS, backoff

log = logging.getLogger(__name__)

# The first one is read. The second one is only used to check it.
HOSTS: Final = ("jetstream.us-west.bsky.network", "jetstream.us-east.bsky.network")
METHOD: Final = "network.bsky.jetstream.subscribeEvents"
PROTOCOL: Final = "xrpc.v1.json"
IDLE_S: Final = 30.0
MAX_FRAME: Final = 8 << 20


class Connection(Protocol):
    def recv(self, timeout: float | None = None) -> str | bytes: ...
    def close(self) -> None: ...


class _Dropped(Exception):
    """The connection ended early. Reading resumes after the last event."""


def open_stream(url: str) -> Connection:
    """Open the WebSocket. Frames are compressed with a shared dictionary, so the protocol's own is off."""
    protocols = [Subprotocol(PROTOCOL)]
    return ws_connect(
        url, subprotocols=protocols, open_timeout=20, close_timeout=2, max_size=MAX_FRAME, compression=None
    )


def fetch_dictionary(host: str) -> bytes:
    """Download the current compression dictionary."""
    url = f"https://{host}/xrpc/network.bsky.jetstream.getZstdDictionary"
    with urllib.request.urlopen(url, timeout=30) as response:
        return bytes(response.read(4 << 20))


class LiveSource:
    """Serves hours that are still inside the live stream's look-back window."""

    name = "live"

    def __init__(
        self,
        host: str,
        *,
        connect: Callable[[str], Connection] = open_stream,
        dictionary: Callable[[str], bytes] = fetch_dictionary,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = host
        self.bytes_read = 0
        self._connect = connect
        self._fetch_dictionary = dictionary
        self._dictionary: zstandard.ZstdCompressionDict | None = None
        self._sleep = sleep

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        """Yield the events of a period, reconnecting after the last one seen if the connection drops."""
        cursor, last_seq, failures = start_us, 0, 0
        while True:
            try:
                for event in self._stream(cursor):
                    if event.seq <= last_seq:
                        continue
                    last_seq = cursor = event.seq
                    failures = 0
                    if event.seen_us >= end_us:
                        return
                    if event.seen_us >= start_us and event.kind != "identity":
                        yield event
            except (_Dropped, ConnectionClosed, WebSocketException, OSError) as error:
                failures += 1
                if failures >= ATTEMPTS:
                    raise SourceError(
                        f"live stream failed {failures} times in a row: {type(error).__name__}"
                    ) from error
                log.info("reconnecting", extra={"reason": type(error).__name__, "failures": failures})
                self._sleep(backoff(failures))

    def _stream(self, cursor: int) -> Iterator[Event]:
        """Yield events from one connection. A cursor from 10^15 up is a time, below that a seq."""
        if self._dictionary is None:
            self._dictionary = zstandard.ZstdCompressionDict(self._fetch_dictionary(self.host))
        unpack = zstandard.ZstdDecompressor(dict_data=self._dictionary)
        query: list[tuple[str, str | int]] = [
            ("cursor", cursor),
            ("zstdDictionary", self._dictionary.dict_id()),
        ]
        query += [("collections", name) for name in COLLECTIONS] + [
            ("kinds", kind) for kind in ("commit", "account", "sync")
        ]
        try:
            connection = self._connect(f"wss://{self.host}/xrpc/{METHOD}?{urlencode(query)}")
        except InvalidStatus as error:
            self._refused(error)
            raise
        try:
            while True:
                try:
                    frame = connection.recv(timeout=IDLE_S)
                except TimeoutError as error:
                    raise _Dropped("no data") from error
                self.bytes_read += len(frame)
                try:
                    text = (
                        unpack.decompress(frame, max_output_size=MAX_FRAME)
                        if isinstance(frame, bytes)
                        else frame
                    )
                    message = orjson.loads(text)
                except (zstandard.ZstdError, orjson.JSONDecodeError) as error:
                    raise _Dropped("unreadable frame") from error
                if (event := parse_message(message)) is not None:
                    yield event
        finally:
            connection.close()

    def _refused(self, error: InvalidStatus) -> None:
        """Raise if trying again cannot help. Otherwise prepare for the next attempt."""
        code = error.response.status_code
        body = (error.response.body or b"")[:300].decode("utf-8", "replace")
        if "CursorTooOld" in body:
            raise HourUnavailable("the live stream no longer reaches back this far") from error
        if "UnknownZstdDictionary" in body:
            self._dictionary = None
        elif 400 <= code < 500 and code != 429:
            raise SourceError(f"the live stream refused the request: HTTP {code} {body}") from error


def parse_message(message: dict[str, Any]) -> Event | None:
    """Turn one frame into an event, or None for a notice that carries none."""
    if message.get("$type") == "error":
        raise _Dropped(str(message.get("error"))[:80])
    payload = message.get("payload")
    if not isinstance(payload, dict):
        raise SourceError("the live stream sent a frame without a payload")
    kind = str(payload.get("$type", "")).rpartition("#")[2]
    if kind == "info":
        if payload.get("name") == "OutdatedCursor":
            raise HourUnavailable("the live stream no longer reaches back this far")
        return None
    try:
        seq, did = int(payload["seq"]), str(payload["did"])
        seen_us = parse_time_us(payload.get("witnessedAt") or payload["time"])
        if seen_us is None:
            raise ValueError("time")
        if kind == "commit":
            record = payload.get("record")
            operation, collection, rkey = (str(payload[key]) for key in ("operation", "collection", "rkey"))
            return Event(
                seq, seen_us, did, operation, collection, rkey, record if isinstance(record, dict) else None
            )
        account = payload.get("account") or {}
        active = kind != "account" or account.get("active") is True
        return Event(seq, seen_us, did, kind, active=active, status=account.get("status"))
    except (KeyError, TypeError, ValueError) as error:
        raise SourceError(f"the live stream sent an unexpected {kind or 'frame'}: {error}") from error
