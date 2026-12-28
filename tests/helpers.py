"""Builders for synthetic events. No test uses real accounts or posts."""

import hashlib
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from live_ranking.events import LIKE, POST, REPOST, TID_ALPHABET, Event, from_us
from live_ranking.jobs import entry_for
from live_ranking.rows import HourRows
from live_ranking.storage.store import Store, floor_hour

START = datetime(2026, 11, 3, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)
FULL = {"post": POST, "like": LIKE, "repost": REPOST}


def tid(time_us: int) -> str:
    """Encode a time as a record key."""
    value = time_us << 10
    return "".join(TID_ALPHABET[(value >> (5 * i)) & 31] for i in range(12, -1, -1))


def number(name: str) -> int:
    """Return what the ranking tables have in place of an account id, or of a post named "account/key"."""
    return int.from_bytes(hashlib.md5(name.encode()).digest()[8:], "little")


def iso(time_us: int) -> str:
    return from_us(time_us).isoformat().replace("+00:00", "Z")


def post(
    seq: int, time_us: int, did: str, rkey: str, text: str, *, kind: str = "create", **extra: Any
) -> Event:
    return Event(seq, time_us, did, kind, POST, rkey, {"text": text, "createdAt": iso(time_us), **extra})


def reaction(
    seq: int, time_us: int, did: str, rkey: str, subject: tuple[str, str], *, kind: str = LIKE
) -> Event:
    record = {"subject": {"uri": f"at://{subject[0]}/{POST}/{subject[1]}"}, "createdAt": iso(time_us)}
    return Event(seq, time_us, did, "create", kind, rkey, record)


def delete(seq: int, time_us: int, did: str, rkey: str, collection: str = POST) -> Event:
    return Event(seq, time_us, did, "delete", collection, rkey)


def account(seq: int, time_us: int, did: str, status: str | None, *, active: bool = False) -> Event:
    return Event(seq, time_us, did, "account", active=active, status=status)


def write(store: Store, hour: datetime, events: Iterable[Event]) -> None:
    """Store events as one complete hour."""
    rows = HourRows(hour)
    for event in events:
        rows.add(event)
    store.write_hour(rows.finish(), entry_for(rows, source="test", host="test", at=datetime.now(UTC)))


def write_all(store: Store, start: datetime, hours: int, events: Iterable[Event]) -> None:
    """Store consecutive hours, including empty ones, with a single ledger update."""
    split = {start + HOUR * n: HourRows(start + HOUR * n) for n in range(hours)}
    for event in events:
        split[floor_hour(from_us(event.seen_us))].add(event)
    entries = {}
    for hour, rows in split.items():
        for name, table in rows.finish().items() if rows.events else ():
            if table.num_rows:
                store.replace_hours(name, [hour], [(hour, table)])
        entries[hour] = entry_for(rows, source="test", host="test", at=datetime.now(UTC))
    store.update_ledger(lambda ledger: ledger | entries)


class FakeSource:
    """Serves fixed events, and records which periods were asked for."""

    name, host = "fake", "fake.test"

    def __init__(self, events: Iterable[Event], *, failing: Mapping[int, Exception] | None = None) -> None:
        self.all = list(events)
        self.failing = dict(failing or {})
        self.asked: list[int] = []

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        self.asked.append(start_us)
        if start_us in self.failing:
            raise self.failing[start_us]
        return (event for event in self.all if start_us <= event.seen_us < end_us)
