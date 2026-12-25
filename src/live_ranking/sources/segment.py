"""Reads Jetstream archive segments (.jss), the format documented in bluesky-social/jetstream docs/README.md.

A sealed segment is a 256-byte header, zstd-compressed blocks of up to a few thousand events, and a footer.
The footer starts with an index of the blocks and their time ranges, so a reader can fetch one hour without
downloading the whole file. The bloom filters after the index are not used here.
"""

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Final

import libipld
import zstandard

from live_ranking.events import COLLECTIONS, Event

HEADER_BYTES: Final = 256
FRAME_PREFIX: Final = 8
MAX_BLOCKS: Final = 1 << 20
MAX_BLOCK_EVENTS: Final = 1 << 18
MAX_BLOCK_BYTES: Final = 1 << 30

_HEADER: Final = struct.Struct("<4sQHIIIQQqqQQQQQ")
_BLOCK: Final = struct.Struct("<QIIIQQqq")
_CREATE, _UPDATE, _DELETE, _IDENTITY, _ACCOUNT, _SYNC, _CREATE_RESYNC = range(1, 8)
# A resync sends records again as creates. The live stream shows them as plain creates, so they are here too.
_KINDS: Final = {_CREATE: "create", _UPDATE: "update", _DELETE: "delete", _CREATE_RESYNC: "create"}


class SegmentError(Exception):
    """The bytes are not a valid sealed segment, or not one of a version this reader knows."""


@dataclass(frozen=True, slots=True)
class Header:
    block_count: int
    event_count: int
    min_seq: int
    max_seq: int
    min_seen_us: int
    max_seen_us: int
    index_offset: int

    @property
    def index_bytes(self) -> int:
        return self.block_count * _BLOCK.size


@dataclass(frozen=True, slots=True)
class Block:
    """One entry of the block index. ``offset`` points at the length prefix in front of the frame."""

    offset: int
    size: int
    raw_size: int
    events: int
    min_seq: int
    max_seq: int
    min_seen_us: int
    max_seen_us: int

    @property
    def end(self) -> int:
        return self.offset + FRAME_PREFIX + self.size


def parse_header(data: bytes) -> Header:
    """Parse the fixed header of a sealed segment."""
    if len(data) != HEADER_BYTES:
        raise SegmentError(f"header is {len(data)} bytes, expected {HEADER_BYTES}")
    magic, checksum, version, blocks, events, _dids, min_seq, max_seq, min_us, max_us, *offsets = (
        _HEADER.unpack_from(data)
    )
    if magic != b"jss0":
        raise SegmentError("not a segment file")
    if checksum == 0:
        raise SegmentError("segment is not sealed yet")
    if version != 1:
        raise SegmentError(f"segment version {version} is not supported")
    footer, _bloom, _block_bloom, _collections, index = offsets
    if blocks > MAX_BLOCKS or not HEADER_BYTES <= footer <= index:
        raise SegmentError("header fields are inconsistent")
    return Header(blocks, events, min_seq, max_seq, min_us, max_us, index)


def parse_index(data: bytes, header: Header) -> list[Block]:
    """Parse the block index and check it against the header, since nothing else covers its content."""
    if len(data) != header.index_bytes:
        raise SegmentError(f"block index is {len(data)} bytes, expected {header.index_bytes}")
    blocks = [Block(*fields) for fields in _BLOCK.iter_unpack(data)]
    if sum(block.events for block in blocks) != header.event_count:
        raise SegmentError("block index does not add up to the event count")
    position = HEADER_BYTES
    for block in blocks:
        if block.offset != position or block.events > MAX_BLOCK_EVENTS or block.raw_size > MAX_BLOCK_BYTES:
            raise SegmentError("block index is inconsistent")
        position = block.end
    return blocks


def decode_block(data: bytes, block: Block) -> Iterator[Event]:
    """Yield the events of one block that this project stores, in seq order.

    ``data`` holds the length prefix and the frame. zstd checks the content against its own checksum.
    """
    if len(data) != FRAME_PREFIX + block.size or int.from_bytes(data[:FRAME_PREFIX], "little") != block.size:
        raise SegmentError("block length does not match the index")
    try:
        body = zstandard.ZstdDecompressor().decompress(
            data[FRAME_PREFIX:], max_output_size=max(block.raw_size, 1)
        )
    except zstandard.ZstdError as error:
        raise SegmentError(f"block does not decompress: {error}") from error
    if len(body) != block.raw_size:
        raise SegmentError("block has the wrong size")
    return _decode_body(body, block.events)


def _decode_body(body: bytes, expected: int) -> Iterator[Event]:
    """Decode the columnar body: fixed-width columns first, then each text column as one run of bytes."""
    if len(body) < 4 or (count := int.from_bytes(body[:4], "little")) != expected:
        raise SegmentError("block has the wrong event count")
    try:
        columns, position = [], 4
        for code in "QqqBBHBBI":
            layout = struct.Struct(f"<{count}{code}")
            columns.append(layout.unpack_from(body, position))
            position += layout.size
    except struct.error as error:
        raise SegmentError("block is truncated") from error
    seqs, seen, _indexed, kinds, *lengths = columns
    starts = []
    for column in lengths:
        starts.append(position)
        position += sum(column)
    if position != len(body):
        raise SegmentError("block has the wrong length")
    return _rows(body, seqs, seen, kinds, lengths, starts)


def _rows(
    body: bytes,
    seqs: tuple[int, ...],
    seen: tuple[int, ...],
    kinds: tuple[int, ...],
    lengths: list[tuple[int, ...]],
    starts: list[int],
) -> Iterator[Event]:
    at_collection, at_did, at_rkey, _at_rev, at_payload = starts
    for seq, seen_us, kind, collection_size, did_size, rkey_size, payload_size in zip(
        seqs, seen, kinds, lengths[0], lengths[1], lengths[2], lengths[4], strict=True
    ):
        collection = body[at_collection : at_collection + collection_size]
        did = body[at_did : at_did + did_size]
        rkey = body[at_rkey : at_rkey + rkey_size]
        payload = body[at_payload : at_payload + payload_size]
        at_collection += collection_size
        at_did += did_size
        at_rkey += rkey_size
        at_payload += payload_size
        if kind in _KINDS:
            name = collection.decode("utf-8", "replace")
            if name in COLLECTIONS:
                record = None if kind == _DELETE else _record(payload)
                yield Event(
                    seq,
                    seen_us,
                    did.decode("utf-8", "replace"),
                    _KINDS[kind],
                    name,
                    rkey.decode("utf-8", "replace"),
                    record,
                )
        elif kind == _ACCOUNT:
            body_of = _record(payload) or {}
            status = body_of.get("status")
            yield Event(
                seq, seen_us, did.decode("utf-8", "replace"), "account",
                active=body_of.get("active") is True, status=status if isinstance(status, str) else None,
            )  # fmt: skip
        elif kind == _SYNC:
            yield Event(seq, seen_us, did.decode("utf-8", "replace"), "sync")
        elif kind != _IDENTITY:
            raise SegmentError(f"unknown event kind {kind}")


def _record(payload: bytes) -> dict[str, Any] | None:
    """Decode a record. None marks one that is unreadable; the caller counts it as rejected."""
    try:
        record = libipld.decode_dag_cbor(payload)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None
