"""Writes archive segments for tests, following docs/README.md of bluesky-social/jetstream."""

import struct
from collections.abc import Iterable
from typing import Any

import libipld
import zstandard

from live_ranking.events import Event

KINDS = {"create": 1, "update": 2, "delete": 3, "identity": 4, "account": 5, "sync": 6, "resync": 7}


def encode_block(events: list[Event], *, resync: Iterable[int] = ()) -> bytes:
    """Encode the uncompressed body of one block. ``resync`` lists the seqs to mark as resync records."""
    again, rows = set(resync), []
    for event in events:
        kind, payload = event.kind, b""
        if event.record is not None:
            payload = libipld.encode_dag_cbor(event.record)
        elif kind == "account":
            payload = libipld.encode_dag_cbor(_account(event))
        number = KINDS["resync" if event.seq in again else kind]
        texts = [part.encode() for part in (event.collection, event.did, event.rkey, "3l3qo2vutsw2b")]
        rows.append((event.seq, event.seen_us, 0, number, *map(len, texts), len(payload), *texts, payload))
    columns = list(zip(*rows, strict=True)) if rows else [()] * 14
    body = struct.pack("<I", len(rows))
    for code, column in zip("QqqBBHBBI", columns[:9], strict=True):
        body += struct.pack(f"<{len(rows)}{code}", *column)
    return body + b"".join(b"".join(column) for column in columns[9:])


def _account(event: Event) -> dict[str, Any]:
    body: dict[str, Any] = {"did": event.did, "seq": event.seq, "active": event.active}
    return body | ({"status": event.status} if event.status else {})


def encode_segment(
    events: list[Event], *, per_block: int = 4, checksum: int = 0xABC, resync: Iterable[int] = ()
) -> bytes:
    """Encode a sealed segment. The checksum is arbitrary, because the reader only checks that it is set."""
    frames, index, offset = [], [], 256
    for start in range(0, len(events), per_block):
        part = events[start : start + per_block]
        body = encode_block(part, resync=resync)
        frame = zstandard.ZstdCompressor(write_checksum=True).compress(body)
        frames.append(struct.pack("<Q", len(frame)) + frame)
        seqs, times = [e.seq for e in part], [e.seen_us for e in part]
        index.append(
            struct.pack(
                "<QIIIQQqq",
                offset,
                len(frame),
                len(body),
                len(part),
                min(seqs),
                max(seqs),
                min(times),
                max(times),
            )
        )
        offset += len(frames[-1])
    seqs, times = [e.seq for e in events], [e.seen_us for e in events]
    bounds = (min(seqs), max(seqs), min(times), max(times))
    header = struct.pack(
        "<4sQHIIIQQqqQQQQQ",
        b"jss0",
        checksum,
        1,
        len(index),
        len(events),
        1,
        *bounds,
        offset,
        offset,
        offset,
        offset,
        offset,
    )
    return header.ljust(256, b"\0") + b"".join(frames) + b"".join(index) + b"bloom filters, not read"
