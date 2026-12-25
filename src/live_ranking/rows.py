"""Turns one hour of events into table rows."""

from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

import pyarrow as pa
from pyiceberg.io.pyarrow import schema_to_pyarrow

from live_ranking.events import COLLECTIONS, HOUR_US, POST, Event, parse_time_us, tid_time_us, to_us
from live_ranking.storage.schema import SCHEMAS

# A created record whose key or createdAt is this much older than the event is a repo resync or an import.
OLD_AFTER_US: Final = 24 * HOUR_US
BATCH_ROWS: Final = 50_000
MAX_REJECTED_SHARE: Final = 0.005
MIN_REJECTED: Final = 100

# Upper bounds for text from the network. The post limits are the lexicon's; the others are generous.
MAX_TEXT, MAX_LINK, MAX_ALT, MAX_SHORT, MAX_ITEMS = 3_000, 2_000, 2_000, 200, 50

ARROW_SCHEMAS: Final = {
    name: schema_to_pyarrow(schema, include_field_ids=False) for name, schema in SCHEMAS.items()
}


class Unreadable(ValueError):
    """A record lacks something every record of its kind must have."""


class TooManyRejects(Exception):
    """So many events were unreadable that the format has probably changed."""


class HourRows:
    """Collects the rows of one hour. Content is copied out field by field, never kept as sent."""

    def __init__(self, hour: datetime) -> None:
        if hour.tzinfo is None or (hour.minute, hour.second, hour.microsecond) != (0, 0, 0):
            raise ValueError(f"not a whole hour with a time zone: {hour!r}")
        self.hour = hour
        self.start_us = to_us(hour)
        self.end_us = self.start_us + HOUR_US
        self.events = self.first_seq = self.last_seq = 0
        self.counts: Counter[str] = Counter()
        self._rows: dict[str, list[tuple[Any, ...]]] = {name: [] for name in SCHEMAS}
        self._batches: dict[str, list[pa.RecordBatch]] = {name: [] for name in SCHEMAS}

    def add(self, event: Event) -> None:
        """Add one event. Events must arrive in seq order and belong to this hour."""
        if not self.start_us <= event.seen_us < self.end_us:
            raise ValueError("event is outside this hour")
        if event.seq <= self.last_seq:
            raise ValueError("events are out of order")
        self.first_seq = self.first_seq or event.seq
        self.last_seq = event.seq
        self.events += 1
        seen = (self.start_us, event.seen_us, event.seq)
        try:
            self._route(event, seen)
        except Unreadable as error:
            self._put("rejects", (*seen, COLLECTIONS.get(event.collection, "other"), str(error)))

    def finish(self) -> dict[str, pa.Table]:
        """Return one Arrow table per table name, or raise if too much was unreadable."""
        rejected = self.counts["rejects"]
        if rejected > max(MIN_REJECTED, self.events * MAX_REJECTED_SHARE):
            raise TooManyRejects(f"{rejected} of {self.events} events could not be read")
        for name in SCHEMAS:
            self._flush(name)
        return {name: pa.Table.from_batches(self._batches[name], ARROW_SCHEMAS[name]) for name in SCHEMAS}

    def _route(self, event: Event, seen: tuple[int, int, int]) -> None:
        if event.kind in ("account", "sync"):
            name = "sync" if event.kind == "sync" else "status"
            self._put("account_events", (*seen, event.did, name, event.active, event.status))
            return
        collection = COLLECTIONS.get(event.collection)
        if collection is None:
            self.counts["skipped"] += 1
            return
        key = (event.did, event.rkey)
        if event.kind == "delete":
            self._put("deletes", (*seen, *key, collection))
            return
        record = event.record
        if record is None:
            raise Unreadable("no record")
        created_us = parse_time_us(record.get("createdAt"))
        old = _is_old(event, created_us)
        if event.kind == "create" and old:
            self._put("resent", (*seen, *key, collection))
        elif event.collection == POST:
            content = (created_us, *post_content(record))
            if event.kind == "create":
                self._put("posts", (*seen, *key, *content, None, None))
            elif not old:
                self._put("post_edits", (*seen, *key, *content, None))
            else:
                # Bluesky shows edits made in the first five minutes. A later one still means that the author
                # replaced the text, so the stored version has to go.
                self._put("deletes", (*seen, *key, collection))
        elif event.kind == "create" and (subject := reaction_subject(record)) is not None:
            self._put(collection + "s", (*seen, *key, *subject, None))
        else:
            # A like of a feed or list, or an edited like. Neither says anything about a post.
            self.counts["skipped"] += 1

    def _put(self, name: str, row: tuple[Any, ...]) -> None:
        self.counts[name] += 1
        rows = self._rows[name]
        rows.append(row)
        if len(rows) >= BATCH_ROWS:
            self._flush(name)

    def _flush(self, name: str) -> None:
        rows, schema = self._rows[name], ARROW_SCHEMAS[name]
        if rows:
            columns = [
                pa.array(column, type=field.type)
                for column, field in zip(zip(*rows, strict=True), schema, strict=True)
            ]
            self._batches[name].append(pa.RecordBatch.from_arrays(columns, schema=schema))
            rows.clear()


def _is_old(event: Event, created_us: int | None) -> bool:
    limit = event.seen_us - OLD_AFTER_US
    key_us = tid_time_us(event.rkey)
    return (key_us is not None and key_us < limit) or (created_us is not None and created_us < limit)


def reaction_subject(record: Mapping[str, Any]) -> tuple[str, str, str | None] | None:
    """Return (author, post key, reposter) for a like or repost of a post, or None for other subjects."""
    uri = _text(record, "subject", "uri", limit=MAX_LINK)
    if uri is None:
        raise Unreadable("no subject")
    subject = split_uri(uri)
    if subject is None or subject[1] != POST:
        return None
    via = split_uri(_text(record, "via", "uri", limit=MAX_LINK) or "")
    return subject[0], subject[2], via[0] if via else None


def split_uri(uri: str) -> tuple[str, str, str] | None:
    """Split at://did/collection/key."""
    parts = uri.split("/")
    if len(parts) != 5 or parts[0] != "at:" or not all(parts[2:]):
        return None
    return parts[2], parts[3], parts[4]


def post_content(record: Mapping[str, Any]) -> tuple[Any, ...]:
    """Return the content columns after created_at, in schema order."""
    text = record.get("text")
    if not isinstance(text, str):
        raise Unreadable("no text")
    embed = _map(record, "embed")
    kind = (_text(embed, "$type") or "").rpartition(".")[2] or None
    media = _map(embed, "media") if kind == "recordWithMedia" else embed
    quoted = _map(embed, "record", "record") if kind == "recordWithMedia" else _map(embed, "record")
    link = _map(media, "external")
    images = _items(media, "images") or _items(media, "items") or [media]
    features = [feature for facet in _items(record, "facets") for feature in _items(facet, "features")]
    return (
        text[:MAX_TEXT],
        _strings(record, "langs"),
        _text(record, "reply", "parent", "uri", limit=MAX_LINK),
        _text(record, "reply", "root", "uri", limit=MAX_LINK),
        kind,
        _text(quoted, "uri", limit=MAX_LINK),
        _text(link, "uri", limit=MAX_LINK),
        _text(link, "title", limit=MAX_LINK),
        _text(link, "description", limit=MAX_LINK),
        [alt for image in images if (alt := _text(image, "alt", limit=MAX_ALT))],
        [tag for feature in features if (tag := _text(feature, "tag"))][:MAX_ITEMS]
        + _strings(record, "tags"),
        [label for value in _items(_map(record, "labels"), "values") if (label := _text(value, "val"))],
    )


def _map(value: Mapping[str, Any], *path: str) -> Mapping[str, Any]:
    """Follow a path of keys and return the mapping there, or an empty one."""
    found: Any = value
    for key in path:
        found = found.get(key) if isinstance(found, Mapping) else None
    return found if isinstance(found, Mapping) else {}


def _text(value: Mapping[str, Any], *path: str, limit: int = MAX_SHORT) -> str | None:
    """Follow a path of keys and return the string there, cut to ``limit``, or None."""
    found = _map(value, *path[:-1]).get(path[-1])
    return found[:limit] if isinstance(found, str) else None


def _items(value: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    found = value.get(key)
    return (
        [item for item in found[:MAX_ITEMS] if isinstance(item, Mapping)] if isinstance(found, list) else []
    )


def _strings(value: Mapping[str, Any], key: str) -> list[str]:
    found = value.get(key)
    return (
        [item[:MAX_SHORT] for item in found[:MAX_ITEMS] if isinstance(item, str)]
        if isinstance(found, list)
        else []
    )
