import struct
from contextlib import suppress
from pathlib import Path

import pytest
import zstandard
from hypothesis import given
from hypothesis import strategies as st

from live_ranking.events import LIKE, POST, REPOST, Event, to_us
from live_ranking.sources import segment as s
from tests.helpers import START, account, delete, post, reaction, tid
from tests.segments import encode_block, encode_segment

GOLDEN = Path(__file__).parent / "fixtures" / "jetstream"
T = to_us(START)


def read(data: bytes) -> list[Event]:
    header = s.parse_header(data[: s.HEADER_BYTES])
    blocks = s.parse_index(data[header.index_offset : header.index_offset + header.index_bytes], header)
    return [event for block in blocks for event in s.decode_block(data[block.offset : block.end], block)]


def test_segment_written_by_the_reference_implementation() -> None:
    data = (GOLDEN / "golden_seal.bin").read_bytes()
    header = s.parse_header(data[:256])
    assert (header.block_count, header.event_count, header.min_seq, header.max_seq) == (1, 2, 1, 2)
    assert (header.min_seen_us, header.max_seen_us) == (100, 200)
    # The payloads are not records. They must come back as unreadable instead of failing the block.
    assert read(data) == [
        Event(1, 100, "did:plc:a", "create", POST, "k1"),
        Event(2, 200, "did:plc:b", "create", LIKE, "k2"),
    ]


def test_block_written_by_the_reference_implementation() -> None:
    frame = (GOLDEN / "golden_block.bin").read_bytes()
    frame = frame if frame[:4] == b"\x28\xb5\x2f\xfd" else frame[8:]
    raw = len(zstandard.ZstdDecompressor().decompress(frame, max_output_size=1 << 16))
    block = s.Block(0, len(frame), raw, 3, 1, 3, 0, 0)
    assert list(s.decode_block(struct.pack("<Q", len(frame)) + frame, block)) == [
        Event(
            1,
            1_700_000_000_000_000,
            "did:plc:abcdefghijklmnopqrstuvwx",
            "create",
            POST,
            "3l3qo2vuowo2b",
            {"hello": 5},
        ),
        Event(3, 1_700_000_002_000_000, "did:plc:zzzzzzzzzzzzzzzzzzzzzzzz", "delete", LIKE, "3l3qo2vuowo2c"),
    ]


def test_every_kind_survives_a_round_trip() -> None:
    events = [
        post(1, T, "did:a", tid(T), "caf\u00e9 \U0001f600"),
        post(2, T + 1, "did:a", tid(T), "edited", kind="update"),
        reaction(3, T + 2, "did:b", tid(T + 2), ("did:a", tid(T)), kind=REPOST),
        delete(4, T + 3, "did:a", tid(T)),
        account(5, T + 4, "did:a", "deleted"),
        account(6, T + 5, "did:a", None, active=True),
        Event(7, T + 6, "did:c", "sync"),
    ]
    assert read(encode_segment(events, per_block=3)) == events


def test_resync_records_look_like_creates_and_other_kinds_are_left_out() -> None:
    events = [
        post(1, T, "did:a", tid(T), "again"),
        Event(2, T, "did:a", "identity"),
        Event(3, T, "did:a", "create", "app.bsky.graph.follow", "k", {"subject": "did:b"}),
    ]
    assert read(encode_segment(events, resync=[1])) == [events[0]]


GOOD = encode_segment([post(n, T + n, "did:a", tid(T + n), f"text {n}") for n in range(1, 10)])


def changed(offset: int, value: bytes) -> bytes:
    return GOOD[:offset] + value + GOOD[offset + len(value) :]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (GOOD[:100], "header is"),
        (changed(0, b"nope"), "not a segment"),
        (changed(4, bytes(8)), "not sealed"),
        (changed(12, b"\x02"), "version 2"),
        (changed(18, b"\x63"), "add up"),
        (changed(256, b"\x63"), "does not match the index"),
        (changed(280, b"\xff\xff\xff"), "decompress|wrong"),
    ],
)
def test_damaged_segments_are_refused(data: bytes, reason: str) -> None:
    with pytest.raises(s.SegmentError, match=reason):
        read(data)


@given(st.binary(max_size=400), st.integers(0, 5))
def test_any_block_body_is_decoded_or_refused(body: bytes, events: int) -> None:
    with suppress(s.SegmentError):
        list(s._decode_body(body, events))


@given(st.data())
def test_a_damaged_block_body_never_yields_wrong_lengths(data: st.DataObject) -> None:
    body = bytearray(encode_block([post(n, T, "did:a", "k" * n, "x") for n in range(1, 4)]))
    at = data.draw(st.integers(0, len(body) - 1))
    body[at] ^= data.draw(st.integers(1, 255))
    try:
        found = list(s._decode_body(bytes(body), 3))
    except s.SegmentError:
        return
    assert len(found) <= 3
