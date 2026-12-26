"""The event model shared by the live stream and the archive."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol

POST: Final = "app.bsky.feed.post"
LIKE: Final = "app.bsky.feed.like"
REPOST: Final = "app.bsky.feed.repost"
COLLECTIONS: Final = {POST: "post", LIKE: "like", REPOST: "repost"}

HOUR_US: Final = 3_600_000_000
TID_ALPHABET: Final = "234567abcdefghijklmnopqrstuvwxyz"  # pragma: allowlist secret
_TID_DIGITS: Final = {char: digit for digit, char in enumerate(TID_ALPHABET)}


@dataclass(frozen=True, slots=True)
class Event:
    """One change on the network, as first seen by a Jetstream host.

    ``kind`` is create, update, delete, account or sync. ``seq`` orders events on one host and has no
    meaning on another. ``seen_us`` is the host's own clock in unix microseconds and never decreases with
    ``seq``, so it is the only time used for ordering, partitioning and data splits.
    """

    seq: int
    seen_us: int
    did: str
    kind: str
    collection: str = ""
    rkey: str = ""
    record: Mapping[str, Any] | None = None
    active: bool = True
    status: str | None = None


class HourUnavailable(Exception):
    """The source cannot serve the whole of the requested period."""


class SourceError(Exception):
    """The source failed after bounded retries."""


class SourceBusy(SourceError):
    """The source asks for a longer break than the caller can wait. Nothing is wrong with the hour."""


class Source(Protocol):
    """Yields events with ``start_us <= seen_us < end_us`` in ``seq`` order, or raises."""

    name: str
    host: str

    def events(self, start_us: int, end_us: int) -> Iterator[Event]: ...


def tid_time_us(rkey: str) -> int | None:
    """Return the creation time encoded in a record key, or None if the key is not a TID.

    A TID is 13 base32 characters; its top 53 bits are microseconds since the unix epoch.
    """
    if len(rkey) != 13:
        return None
    value = 0
    for char in rkey:
        digit = _TID_DIGITS.get(char)
        if digit is None:
            return None
        value = value << 5 | digit
    return value >> 10


def first_tid(time_us: int) -> str:
    """Return the lowest TID of a moment. TIDs sort in the order of the times in them."""
    value = time_us << 10
    return "".join(TID_ALPHABET[value >> shift & 31] for shift in range(60, -1, -5))


def parse_time_us(text: object) -> int | None:
    """Parse an RFC 3339 time to unix microseconds. Clients write many variants, so failure is None."""
    if not isinstance(text, str) or len(text) > 64:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return to_us(moment)
    except (OverflowError, ValueError):
        return None


def to_us(moment: datetime) -> int:
    """Convert an aware datetime to unix microseconds without going through a float."""
    delta = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def from_us(value: int) -> datetime:
    """Convert unix microseconds to an aware UTC datetime."""
    seconds, micros = divmod(value, 1_000_000)
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=micros)
