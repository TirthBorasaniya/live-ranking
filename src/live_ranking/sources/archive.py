"""Reads past hours from the Jetstream archive over HTTP. Needs an API key.

The archive is a list of sealed segments. For each hour this client reads the block index of the segments that
cover it and downloads only the blocks it needs, with range requests that resume where they stopped. The host
rewrites segments to remove deleted records, so each request names the version that it continues.
"""

import logging
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import httpx

from live_ranking.events import HOUR_US, Event, HourUnavailable, SourceBusy, SourceError, to_us
from live_ranking.sources.retry import ATTEMPTS, backoff
from live_ranking.sources.segment import (
    HEADER_BYTES,
    Block,
    SegmentError,
    decode_block,
    parse_header,
    parse_index,
)

log = logging.getLogger(__name__)

# Large parts keep the number of requests low. An interrupted part resumes where it stopped.
PART_BYTES: Final = 64 << 20
PAGE: Final = 1000
MAX_READS: Final = 4
# An hour spans two or three segments, and the next hour often starts in the last of them.
KEPT_INDEXES: Final = 8
# The archive refills its byte quota continuously, so waiting is normal during a long backfill.
MAX_QUOTA_WAIT_S: Final = 3600.0


class _Rewritten(Exception):
    """The file is no longer the one that was being read."""


@dataclass(frozen=True, slots=True)
class Segment:
    """One file. It holds events of all kinds, not only those that this project stores."""

    name: str
    min_seen_us: int
    max_seen_us: int
    size: int = 0
    events: int = 0


@dataclass(frozen=True, slots=True)
class Quota:
    """How much a key may download: ``burst`` bytes at once, which refill at ``per_second``."""

    burst: int
    per_second: float


@dataclass(frozen=True, slots=True)
class Plan:
    """What reading some hours will take, estimated from the list of segments."""

    hours: int
    missing_from_archive: int
    download_bytes: int
    events: int


class ArchiveSource:
    """Serves whole hours from sealed segments."""

    name = "archive"

    def __init__(
        self,
        host: str,
        api_key: str,
        *,
        patience_s: float = MAX_QUOTA_WAIT_S,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """``patience_s`` limits the time spent on waiting for the byte quota, over all hours together."""
        if not api_key:
            raise SourceError("the archive needs an API key")
        self.host = host
        self.quota: Quota | None = None
        self._patience_s = patience_s
        self.bytes_read = self.requests = self.quota_waits = 0
        self.quota_wait_s = 0.0
        self._sleep = sleep
        # httpx drops the Authorization header when a redirect leaves the host, so a CDN never sees the key.
        self._http = httpx.Client(
            base_url=f"https://{host}/xrpc/",
            headers={"Authorization": f"Bearer {api_key}", "Accept-Encoding": "identity"},
            timeout=httpx.Timeout(60, connect=20),
            follow_redirects=True,
            transport=transport,
        )
        self._segments: list[Segment] = []
        self._indexes: dict[str, tuple[str | None, list[Block]]] = {}

    def close(self) -> None:
        self._http.close()

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        """Yield the events of a period in order, continuing after the last one if a segment is rewritten."""
        last_seq = 0
        for attempt in range(1, MAX_READS + 1):
            try:
                for event in self._read(start_us, end_us, last_seq):
                    last_seq = event.seq
                    yield event
                return
            except (_Rewritten, SegmentError) as error:
                # A host that sends no version tags shows a rewrite only as bytes that do not decode.
                if attempt == MAX_READS:
                    raise SourceError(f"the hour could not be read in {attempt} attempts: {error}") from error
                log.info("reading the segments again", extra={"reason": str(error)})
                self._segments, self._indexes = [], {}
                self._sleep(backoff(attempt))

    def plan(self, hours: Sequence[datetime]) -> Plan:
        """Estimate the download for some hours. Reads only the list of segments."""
        starts = [to_us(hour) for hour in hours]
        segments = self._list(max(starts, default=0) + HOUR_US)
        first, last = (segments[0].min_seen_us, segments[-1].max_seen_us) if segments else (0, 0)
        size = events = 0.0
        for segment in segments:
            span = max(1, segment.max_seen_us - segment.min_seen_us)
            wanted = sum(
                max(0, min(segment.max_seen_us, start + HOUR_US) - max(segment.min_seen_us, start))
                for start in starts
            )
            size += segment.size * min(1.0, wanted / span)
            events += segment.events * min(1.0, wanted / span)
        missing = sum(not first <= start <= last - HOUR_US for start in starts)
        return Plan(len(starts), missing, round(size), round(events))

    def _read(self, start_us: int, end_us: int, after_seq: int) -> Iterator[Event]:
        segments = self._list(end_us)
        if not segments or segments[0].min_seen_us > start_us:
            raise HourUnavailable("the archive starts after this hour")
        if segments[-1].max_seen_us < end_us:
            raise HourUnavailable("the archive does not reach the end of this hour yet")
        for segment in segments:
            if segment.max_seen_us < start_us or segment.min_seen_us >= end_us:
                continue
            version, blocks = self._index(segment)
            wanted = [
                block
                for block in blocks
                if block.events
                and block.max_seq > after_seq
                and block.max_seen_us >= start_us
                and block.min_seen_us < end_us
            ]
            for block, data in self._blocks(segment, version, wanted):
                for event in decode_block(data, block):
                    if not block.min_seq <= event.seq <= block.max_seq:
                        raise SegmentError("a block holds events that its index does not list")
                    if event.seq > after_seq and start_us <= event.seen_us < end_us:
                        yield event

    # ----- segments -----

    def _list(self, end_us: int) -> list[Segment]:
        """Return all segments in order. The list is kept until an hour lies beyond it."""
        if not self._segments or self._segments[-1].max_seen_us < end_us:
            found: list[Segment] = []
            cursor: str | None = None
            while True:
                page = self._json(
                    "network.bsky.jetstream.listSegments",
                    {"limit": PAGE, **({"cursor": cursor} if cursor else {})},
                )
                try:
                    found += [
                        Segment(
                            s["name"], s["minWitnessedAt"], s["maxWitnessedAt"],
                            int(s.get("sizeBytes", 0)), int(s.get("eventCount", 0)),
                        )
                        for s in page["segments"]
                    ]  # fmt: skip
                except (KeyError, TypeError) as error:
                    raise SourceError("the segment list has an unexpected shape") from error
                cursor = page.get("cursor")
                if not cursor or not page["segments"]:
                    break
            self._segments = found
        return self._segments

    def _index(self, segment: Segment) -> tuple[str | None, list[Block]]:
        """Return the version tag of a segment's file, if the host sends one, and its block index.

        A cache may serve the previous version for some minutes after a rewrite. That version is fine too: the
        archive keeps every delete as an event, and the purge applies them.
        """
        if segment.name not in self._indexes:
            head, version = self._range(segment, None, 0, HEADER_BYTES)
            header = parse_header(head)
            start, end = header.index_offset, header.index_offset + header.index_bytes
            data, version = self._range(segment, version, start, end)
            while len(self._indexes) >= KEPT_INDEXES:
                self._indexes.pop(next(iter(self._indexes)))
            self._indexes[segment.name] = version, parse_index(data, header)
        return self._indexes[segment.name]

    def _blocks(
        self, segment: Segment, version: str | None, wanted: list[Block]
    ) -> Iterator[tuple[Block, bytes]]:
        """Download neighbouring blocks together, at most PART_BYTES at a time."""
        part: list[Block] = []
        for block in [*wanted, None]:
            if part and (
                block is None or block.offset != part[-1].end or block.end - part[0].offset > PART_BYTES
            ):
                data, _ = self._range(segment, version, part[0].offset, part[-1].end)
                for item in part:
                    yield item, data[item.offset - part[0].offset : item.end - part[0].offset]
                part = []
            if block is not None:
                part.append(block)

    # ----- HTTP -----

    def _range(self, segment: Segment, version: str | None, start: int, end: int) -> tuple[bytes, str | None]:
        """Return bytes [start, end) of a segment and its version tag, resuming after interruptions."""
        data, size = bytearray(), end - start
        failures = 0
        while len(data) < size:
            before = len(data)
            try:
                with self._open(segment, version, start + before, end) as response:
                    version = response.headers.get("ETag")
                    for chunk in response.iter_raw():
                        if len(data) + len(chunk) > size:
                            raise SourceError("the archive returned more than requested")
                        data += chunk
                        self.bytes_read += len(chunk)
                if len(data) < size:
                    raise httpx.RemoteProtocolError("the answer ended early")
            except _QuotaUsedUp as quota:
                self._wait_for_quota(quota)
            except httpx.TransportError as error:
                failures = 1 if len(data) > before else failures + 1
                if failures >= ATTEMPTS:
                    reason = type(error).__name__
                    raise SourceError(f"archive download failed {failures} times: {reason}") from error
                self._sleep(backoff(failures))
        return bytes(data), version

    @contextmanager
    def _open(self, segment: Segment, version: str | None, start: int, end: int) -> Iterator[httpx.Response]:
        """Request bytes [start, end) and check that the answer is this range of the expected version.

        The tag may come from a delivery network and need not be the checksum in the segment list, so it is
        compared only with the tag of an earlier answer.
        """
        headers = {"Range": f"bytes={start}-{end - 1}"}
        if version and not version.startswith("W/"):
            headers["If-Range"] = version
        method, params = "network.bsky.jetstream.getSegment", {"name": segment.name}
        self.requests += 1
        with self._http.stream("GET", method, params=params, headers=headers) as response:
            self._note_quota(response)
            code = response.status_code
            if code in (404, 416):
                raise _Rewritten(f"a segment, or a part of it, is gone (HTTP {code})")
            _raise_for_status(response)
            if version and response.headers.get("ETag") != version:
                raise _Rewritten("a segment has a new version")
            if not response.headers.get("Content-Range", "").startswith(f"bytes {start}-{end - 1}/"):
                raise _Rewritten(f"the answer is not the requested range (HTTP {code})")
            yield response

    def _json(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        failures = 0
        while True:
            self.requests += 1
            try:
                response = self._http.get(method, params=params)
                self._note_quota(response)
                _raise_for_status(response)
                self.bytes_read += len(response.content)
                body = response.json()
                break
            except _QuotaUsedUp as quota:
                self._wait_for_quota(quota)
            except (httpx.TransportError, ValueError) as error:
                failures += 1
                if failures >= ATTEMPTS:
                    reason = type(error).__name__
                    raise SourceError(f"archive request failed {failures} times: {reason}") from error
                self._sleep(backoff(failures))
        if not isinstance(body, dict):
            raise SourceError("the archive returned an unexpected answer")
        return body

    def _note_quota(self, response: httpx.Response) -> None:
        """Remember what the host says about the quota of this key. It does so in every answer."""
        try:
            burst, refill, period = (
                int(response.headers[f"headwind-quota-{name}"])
                for name in ("burst-bytes", "refill-bytes", "refill-period-seconds")
            )
            self.quota = Quota(burst, refill / period)
        except (KeyError, ValueError, ZeroDivisionError):
            pass

    def _wait_for_quota(self, quota: "_QuotaUsedUp") -> None:
        if self.quota_wait_s + quota.seconds > self._patience_s:
            raise SourceBusy("the byte quota of the archive is used up") from quota
        self.quota_waits += 1
        self.quota_wait_s += quota.seconds
        log.info("waiting for the archive's byte quota", extra={"seconds": round(quota.seconds)})
        self._sleep(quota.seconds)


class _QuotaUsedUp(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"quota used up, retry in {seconds:.0f} s")
        self.seconds = seconds


def _raise_for_status(response: httpx.Response) -> None:
    """Sort failures into those that waiting can fix, those that retrying can fix, and the rest."""
    code = response.status_code
    if code in (401, 403):
        # Only the first host receives the key. After a redirect the download host is the one that refuses.
        refused = (
            "the download host refused the request"
            if response.history
            else "the archive rejected the API key"
        )
        raise SourceError(f"{refused} (HTTP {code})")
    if code == 429:
        header = response.headers.get("Retry-After", "")
        raise _QuotaUsedUp(min(600.0, max(1.0, float(header) if header.isdecimal() else 5.0)))
    if code >= 500:
        raise httpx.RemoteProtocolError(f"HTTP {code}")
    if code >= 400:
        raise SourceError(f"the archive answered HTTP {code}")
