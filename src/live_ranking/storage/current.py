"""The rules that decide which stored rows still count, given every delete seen since.

Reads and the purge both use ``judge``, so what a reader sees and what stays on disk follow one definition:

* a record is gone once it is deleted, or its account is deleted or taken down;
* the first sighting of a record wins, because a repo resync sends records again;
* after a resync, a record that was not sent again was deleted without the network seeing it;
* an edited post keeps the time it was first seen and shows its newest version.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Final

import duckdb
import pyarrow as pa
import pyarrow.compute as pc

from live_ranking.rows import ARROW_SCHEMAS, OLD_AFTER_US
from live_ranking.storage.schema import CONTENT_COLUMNS, RECORDS
from live_ranking.storage.store import HOUR, Store, floor_hour

# How long the records of a resync may take to arrive after its marker.
RESYNC_SETTLES: Final = timedelta(hours=24)
# A record sent again, or edited, within this time of its creation is stored as a row of its own.
REPEAT_WINDOW: Final = timedelta(microseconds=OLD_AFTER_US) + HOUR
# Two hosts may place an event near an hour boundary on different sides of it.
HOST_OVERLAP: Final = timedelta(minutes=10)

# Everything needed is built in. Nothing may be downloaded while a job runs.
DUCKDB: Final[dict[str, str | bool | int | float | list[str]]] = {
    "autoinstall_known_extensions": "false",
    "autoload_known_extensions": "false",
    # Enough for the busiest hour. More threads would each hold their own buffers.
    "memory_limit": "1GB",
    "threads": 2,
}

_TIME: Final = pa.timestamp("us", tz="UTC")
_KEPT: Final = pa.schema(
    [("seen_at", _TIME), ("seq", pa.int64()), ("sent_again_at", _TIME), ("edited_at", _TIME)]
)
_KEYS: Final = "did, rkey, seen_at, seq, sent_again_at"

_ALIVE: Final = """
WITH synced AS (  -- synced_at stays empty while the records of the resync may still be arriving
    SELECT did, max(seen_at) FILTER (seen_at < $settled) AS synced_at FROM account_events
    WHERE event = 'sync' GROUP BY did
), removed AS (
    SELECT did, max(seen_at) AS removed_at FROM account_events
    WHERE event = 'status' AND status IN ('deleted', 'takendown') GROUP BY did
), tombstones AS (
    SELECT did, rkey, max(seen_at) AS deleted_at FROM deletes WHERE collection = $kind GROUP BY did, rkey
), sightings AS (
    SELECT * FROM around
    WHERE did IN (SELECT did FROM synced) OR (seen_at >= $overlap AND seen_at < $start)
), last_seen AS (
    SELECT did, rkey, max(moment) AS last_at FROM (
        SELECT did, rkey, greatest(seen_at, sent_again_at) AS moment FROM sightings
        UNION ALL
        SELECT did, rkey, seen_at FROM resent WHERE collection = $kind AND did IN (SELECT did FROM synced)
    ) GROUP BY did, rkey
), alive AS (
    SELECT r.did, r.rkey, r.seen_at, r.seq, t.deleted_at, a.removed_at,
        greatest(r.seen_at, r.sent_again_at, c.last_at) AS last_at
    FROM records r
    LEFT JOIN tombstones t ON t.did = r.did AND t.rkey = r.rkey
    LEFT JOIN removed a ON a.did = r.did
    LEFT JOIN synced s ON s.did = r.did
    LEFT JOIN last_seen c ON c.did = r.did AND c.rkey = r.rkey
    WHERE (t.deleted_at IS NULL OR t.deleted_at < r.seen_at)
      AND (a.removed_at IS NULL OR a.removed_at < r.seen_at)
      AND (s.synced_at IS NULL OR greatest(r.seen_at, r.sent_again_at, c.last_at) > s.synced_at)
), live AS (
"""

# A repeated row is the evidence that a resync confirmed the first one. It may only be dropped once the first
# row carries that evidence itself. ``recorded`` says that this holds, or will before the drop is committed.
_FIRST_SIGHTING: Final = """
    SELECT * FROM alive r
    WHERE NOT EXISTS (
        SELECT 1 FROM sightings e
        WHERE e.own AND e.did = r.did AND e.rkey = r.rkey AND (e.seen_at, e.seq) < (r.seen_at, r.seq)
          AND (r.deleted_at IS NULL OR r.deleted_at < e.seen_at)
          AND (r.removed_at IS NULL OR r.removed_at < e.seen_at)
          AND (e.recorded OR e.sent_again_at >= r.seen_at))
    QUALIFY row_number() OVER (PARTITION BY did, rkey ORDER BY seen_at, seq) = 1
)
"""
_NEWEST_EDIT: Final = """
    SELECT * FROM alive r
    WHERE NOT EXISTS (
        SELECT 1 FROM edits e
        WHERE e.did = r.did AND e.rkey = r.rkey AND (e.seen_at, e.seq) > (r.seen_at, r.seq))
)
"""
_NEWER_EDIT: Final = """
LEFT JOIN (SELECT did, rkey, max(seen_at) AS edited_at FROM edits GROUP BY did, rkey) n
    ON n.did = k.did AND n.rkey = k.rkey AND n.edited_at > k.seen_at
"""
_HIDE_INACTIVE: Final = """
WHERE k.did NOT IN (
    SELECT did FROM account_events WHERE event = 'status'
    GROUP BY did HAVING NOT arg_max(active, (seen_at, seq)))
"""


def current(
    store: Store,
    name: str,
    start: datetime,
    end: datetime,
    *,
    through: datetime,
    since: datetime | None = None,
) -> pa.Table:
    """Return the rows of ``name`` first seen in [start, end) that still count at ``through``.

    ``through`` must not be later than the end of the unbroken run of complete hours from ``start``. ``since``
    says that deletes before it are already applied to the stored rows.

    Accounts that are deactivated or suspended at ``through`` are left out. An inactive account cannot write,
    so the change that hides a row is always later than the row.
    """
    kept = judge(store, name, start, end, through=through, since=since)
    hours = [start + HOUR * n for n in range(int((end - start) / HOUR))]
    parts = [content(store, name, hour, kept) for hour in hours]
    return pa.concat_tables(parts) if parts else ARROW_SCHEMAS[name].empty_table()


def judge(
    store: Store,
    name: str,
    start: datetime,
    end: datetime,
    *,
    through: datetime,
    since: datetime | None = None,
    sightings: pa.Table | None = None,
) -> pa.Table:
    """Decide which rows count, without their content: seen_at, seq, sent_again_at and edited_at, in order.

    The purge passes ``sightings``, the rows of all accounts with a recent resync. It then also keeps the rows
    of inactive accounts, because those may come back.
    """
    kind = RECORDS[name]
    since = max(start, since) if since else start
    later = min(end + REPEAT_WINDOW, max(end, through))
    con = duckdb.connect(config=DUCKDB)
    try:
        con.register("records", store.stored(name, start, end))
        con.register("deletes", store.stored("deletes", since, through))
        con.register("resent", store.stored("resent", since, through))
        # A resync that began before the period may still be sending records inside it.
        con.register("account_events", store.stored("account_events", since - RESYNC_SETTLES, through))
        if kind == "post":
            con.register("edits", store.stored("post_edits", start, later))
        if sightings is None:
            around = []
            for table in (each for each, its_kind in RECORDS.items() if its_kind == kind):
                con.register(f"around_{table}", store.stored(table, start - REPEAT_WINDOW, later))
                around.append(f"SELECT {_KEYS}, {table == name} AS own, true AS recorded FROM around_{table}")
        else:
            con.register("known", sightings)
            con.register("before", store.stored(name, start - HOUR, start))
            around = [
                f"SELECT {_KEYS}, source = '{name}' AS own, recorded FROM known",
                f"SELECT {_KEYS}, true, did NOT IN (SELECT did FROM account_events WHERE event = 'sync')"
                " FROM before",
            ]
        con.execute(f"CREATE TEMP VIEW around AS {' UNION ALL '.join(around)}")
        posts = name == "posts"
        query = "".join(
            [
                _ALIVE,
                _NEWEST_EDIT if name == "post_edits" else _FIRST_SIGHTING,
                "SELECT k.seen_at, k.seq,",
                " CASE WHEN k.last_at > k.seen_at THEN k.last_at END AS sent_again_at, ",
                "n.edited_at" if posts else "NULL::TIMESTAMPTZ AS edited_at",
                " FROM live k",
                _NEWER_EDIT if posts else "",
                _HIDE_INACTIVE if sightings is None else "",
                " ORDER BY k.seen_at, k.seq",
            ]
        )
        times = {"settled": through - RESYNC_SETTLES, "overlap": start - HOST_OVERLAP, "start": start}
        kept = con.sql(query, params={"kind": kind, **times}).to_arrow_table()
    finally:
        con.close()
    return kept.cast(_KEPT)


def content(store: Store, name: str, hour: datetime, kept: pa.Table) -> pa.Table:
    """Return the full rows of one hour that ``judge`` kept, in order, with newer versions of posts applied.

    An hour is always read from one host, so ``seq`` identifies a row within it.
    """
    schema = ARROW_SCHEMAS[name]
    mine = kept.filter(
        pc.and_(pc.greater_equal(kept["seen_at"], hour), pc.less(kept["seen_at"], hour + HOUR))
    )
    if not mine.num_rows:
        return schema.empty_table()
    source = store.stored(name, hour, hour + HOUR)
    rows = source if isinstance(source, pa.Table) else source.to_table()
    rows = rows.filter(pc.is_in(rows["seq"], value_set=mine["seq"].combine_chunks())).sort_by("seq")
    mine = mine.sort_by("seq")
    if not rows["seq"].equals(mine["seq"]):
        raise ValueError(f"rows of {name} at {hour} changed while they were being read")
    rows = rows.set_column(
        schema.get_field_index("sent_again_at"), schema.field("sent_again_at"), mine["sent_again_at"]
    )
    edited = mine["edited_at"].is_valid()
    if name == "posts" and pc.any(edited).as_py():
        newer = _newer_versions(store, rows.filter(edited), mine.filter(edited), hour)
        rows = pa.concat_tables([rows.filter(pc.invert(edited)), newer]).sort_by("seq")
    return rows.cast(schema)


def _newer_versions(store: Store, rows: pa.Table, kept: pa.Table, hour: datetime) -> pa.Table:
    """Replace the content of a few posts with that of the edit named in ``kept``."""
    con = duckdb.connect(config=DUCKDB)
    try:
        con.register("posts", rows)
        con.register("kept", kept)
        con.register("edits", store.stored("post_edits", hour, hour + HOUR + REPEAT_WINDOW))
        shown = {column: f"p.{column}" for column in rows.column_names}
        shown |= {column: f"e.{column}" for column in CONTENT_COLUMNS} | {"edited_at": "k.edited_at"}
        found = con.sql(
            f"SELECT {', '.join(shown.values())} FROM posts p JOIN kept k ON k.seq = p.seq"
            " JOIN edits e ON e.did = p.did AND e.rkey = p.rkey AND e.seen_at = k.edited_at"
            " QUALIFY row_number() OVER (PARTITION BY p.seq ORDER BY e.seq DESC) = 1"
        ).to_arrow_table()
    finally:
        con.close()
    schema = rows.schema
    return pa.Table.from_arrays([found[field.name].cast(field.type) for field in schema], schema=schema)


def resync_sightings(
    store: Store, since: datetime, until: datetime, recorded: Iterable[datetime]
) -> dict[str, pa.Table]:
    """Return, per collection, every stored row of the accounts that had a resync in [since, until).

    The purge reads this once per run. A resync repeats records at most REPEAT_WINDOW old, so nothing before
    the first resync minus that window matters. ``recorded`` lists the hours that this run rewrites.
    """
    con = duckdb.connect(config=DUCKDB)
    try:
        con.register("account_events", store.stored("account_events", since, until))
        con.execute(
            "CREATE TEMP TABLE synced AS SELECT DISTINCT did FROM account_events WHERE event = 'sync'"
        )
        ((first,),) = con.execute("SELECT min(seen_at) FROM account_events WHERE event = 'sync'").fetchall()
        start = floor_hour(first - REPEAT_WINDOW) if first else until
        con.register("due", pa.table({"hour": pa.array(sorted(recorded), _TIME)}))
        found = {}
        for kind in dict.fromkeys(RECORDS.values()):
            parts = []
            for table in (each for each, its_kind in RECORDS.items() if its_kind == kind):
                con.register(table, store.stored(table, start, until))
                parts.append(
                    f"SELECT {_KEYS}, '{table}' AS source, seen_hour IN (SELECT hour FROM due) AS recorded"
                    f" FROM {table} WHERE did IN (SELECT did FROM synced)"
                )
            found[kind] = con.sql(" UNION ALL ".join(parts)).to_arrow_table()
        return found
    finally:
        con.close()
