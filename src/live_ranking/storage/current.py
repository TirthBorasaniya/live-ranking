"""The rules that decide which stored rows still count, given every delete seen since.

Reads and the purge both use ``judge``, so what a reader sees and what stays on disk follow one definition:

* a record is gone once it is deleted, or its account is deleted or taken down;
* the first sighting of a record wins, because a repo resync sends records again;
* after a resync, a record that was not sent again was deleted without the network seeing it;
* an edited post keeps the time it was first seen and shows its newest version.
"""

import tempfile
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds

from live_ranking.events import first_tid, to_us
from live_ranking.rows import ARROW_SCHEMAS, OLD_AFTER_US
from live_ranking.storage.schema import CONTENT_COLUMNS, RECORDS
from live_ranking.storage.store import HOUR, Snapshot, Store, floor_hour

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
    # Without knowing how many rows a stream has, DuckDB guesses that it is short and may load all of it for a
    # join. With this off, it loads the right side of each join. The queries put the small table there.
    "disabled_optimizers": "build_side_probe_side",
    # The default is the working directory, which a job may not be allowed to write to.
    "temp_directory": tempfile.gettempdir(),
}

_TIME: Final = pa.timestamp("us", tz="UTC")
_KEPT: Final = pa.schema(
    [("seen_at", _TIME), ("seq", pa.int64()), ("sent_again_at", _TIME), ("edited_at", _TIME)]
)
_KEYS: Final = ("did", "rkey", "seen_at", "seq", "sent_again_at")

# ``near`` holds the rows that may be repeats of, or repeated by, the ones being judged.
_ALIVE: Final = """
WITH synced AS (  -- synced_at stays empty while the records of the resync may still be arriving
    SELECT did, max(seen_at) FILTER (seen_at < $settled) AS synced_at FROM account_events
    WHERE event = 'sync' AND seen_at < $through GROUP BY did
), removed AS (
    SELECT did, max(seen_at) AS removed_at FROM account_events
    WHERE event = 'status' AND status IN ('deleted', 'takendown') AND seen_at < $through GROUP BY did
), tombstones AS (  -- keys hold a time, so nearly all of these rows can be skipped by comparing two strings
    SELECT did, rkey, max(seen_at) AS deleted_at FROM deletes
    WHERE collection = $kind AND seen_at < $through AND (
        (rkey >= $first_key AND rkey < $end_key)
        OR rkey IN (SELECT rkey FROM records WHERE rkey < $first_key OR rkey >= $end_key))
    GROUP BY did, rkey
), near AS (
    SELECT did, rkey, seen_at, seq, sent_again_at, source = $name AS own, recorded
    FROM sightings WHERE collection = $kind
    UNION ALL
    SELECT did, rkey, seen_at, seq, sent_again_at, true, did NOT IN (SELECT did FROM synced) FROM before
), last_seen AS (
    SELECT did, rkey, max(moment) AS last_at FROM (
        SELECT did, rkey, greatest(seen_at, sent_again_at) AS moment FROM near
        UNION ALL
        SELECT did, rkey, seen_at FROM resent WHERE collection = $kind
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
        SELECT 1 FROM near e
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
        SELECT 1 FROM edits e WHERE e.seen_at < $through
          AND e.did = r.did AND e.rkey = r.rkey AND (e.seen_at, e.seq) > (r.seen_at, r.seq))
)
"""
_NEWER_EDIT: Final = """
LEFT JOIN (
    SELECT did, rkey, max(seen_at) AS edited_at FROM edits WHERE seen_at < $through GROUP BY did, rkey
) n ON n.did = k.did AND n.rkey = k.rkey AND n.edited_at > k.seen_at
"""
_HIDE_INACTIVE: Final = """
WHERE k.did NOT IN (
    SELECT did FROM account_events WHERE event = 'status' AND seen_at < $through
    GROUP BY did HAVING NOT arg_max(active, (seen_at, seq)))
"""


@dataclass(frozen=True, slots=True)
class Evidence:
    """What is known about deletes and resyncs around some hours, for judging each of them.

    It is loaded once. Reading these tables again for every hour would open thousands of files for each.
    ``sightings`` holds the keys of the nearby rows of all accounts with a resync, with the table they are in.
    """

    deletes: pa.Table
    account_events: pa.Table
    resent: pa.Table
    edits: pa.Table
    sightings: pa.Table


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
    hours = [start + HOUR * n for n in range(int((end - start) / HOUR))]
    since = max(start, since) if since else start
    evidence = gather(store, hours, [name], since=since, accounts_since=since, through=through, statuses=True)
    stored = store.snapshot(name, start - HOUR, end)
    edits = store.snapshot("post_edits", start, end + REPEAT_WINDOW) if name == "posts" else None
    kept = judge(
        name, keys(stored, start, end), start, end, evidence,
        before=last_keys(stored, start), through=through, hide_inactive=True,
    )  # fmt: skip
    parts = [content(stored, hour, kept, edits) for hour in hours]
    return pa.concat_tables(parts) if parts else ARROW_SCHEMAS[name].empty_table()


def keys(stored: Snapshot, start: datetime, end: datetime) -> pa.Table:
    """Return the columns of the rows seen in [start, end) that ``judge`` needs."""
    columns = [*_KEYS, *(["edited_at"] if stored.name == "posts" else [])]
    return stored.scan(start, end, columns).read_all()


def last_keys(stored: Snapshot, hour: datetime) -> pa.Table:
    """Return the keys of the rows seen in the minutes before ``hour``, which its first rows may repeat."""
    late = ds.field("seen_at") >= hour - HOST_OVERLAP
    return stored.scan(hour - HOUR, hour, _KEYS, late).read_all()


def gather(
    store: Store,
    hours: Sequence[datetime],
    names: Collection[str],
    *,
    since: datetime,
    accounts_since: datetime,
    through: datetime,
    rewritten: Collection[datetime] | None = None,
    statuses: bool = False,
) -> Evidence:
    """Load the evidence for judging the rows of the tables ``names`` in ``hours``, which must be sorted.

    Deletes seen in [since, through) are used, and account events seen in [accounts_since, through). The purge
    lists the hours that it is about to rewrite. ``statuses`` adds the changes that only hide an account.
    """
    kinds = sorted({RECORDS[name] for name in names})
    # No stored record has a key older than this. The keys of other clients need not hold a time.
    oldest = first_tid(to_us(hours[0]) - OLD_AFTER_US)
    wanted = f"(rkey >= '{oldest}' OR NOT regexp_full_match(rkey, '[2-7a-z]{{13}}')) AND collection IN ?"
    con = duckdb.connect(config=DUCKDB)

    def stored(name: str, start: datetime, end: datetime, columns: Sequence[str]) -> None:
        con.register("stored", store.snapshot(name, start, end).scan(start, end, columns))

    try:
        columns = ["collection", "did", "rkey", "seen_at"]
        stored("deletes", since, through, columns)
        deletes = con.sql(f"SELECT * FROM stored WHERE {wanted}", params=[kinds]).to_arrow_table()
        # A resync that began before the period may still be sending records inside it.
        events = ["did", "event", "active", "status", "seen_at", "seq"]
        stored("account_events", accounts_since - RESYNC_SETTLES, through, events)
        some = "" if statuses else "WHERE event = 'sync' OR status IN ('deleted', 'takendown')"
        accounts = con.sql(f"SELECT * FROM stored {some}").to_arrow_table()
        con.register("accounts", accounts)
        con.execute("CREATE TEMP TABLE synced AS SELECT DISTINCT did FROM accounts WHERE event = 'sync'")
        stored("resent", since, through, columns)
        resent = con.sql(
            f"SELECT * FROM stored WHERE {wanted} AND did IN (SELECT did FROM synced)", params=[kinds]
        ).to_arrow_table()
        con.register("rewritten", pa.table({"hour": pa.array(sorted(rewritten or []), _TIME)}))
        recorded = "true" if rewritten is None else "seen_hour IN (SELECT hour FROM rewritten)"
        ((first,),) = con.execute("SELECT min(seen_at) FROM accounts WHERE event = 'sync'").fetchall()
        # A resync repeats records at most REPEAT_WINDOW old. Older ones are in ``resent``.
        begin = floor_hour(first - REPEAT_WINDOW) if first else through
        parts = []
        for table, kind in RECORDS.items():
            for start, end in _spans(hours, REPEAT_WINDOW, HOUR + REPEAT_WINDOW) if kind in kinds else ():
                stored(table, max(start, begin), min(end, through), [*_KEYS, "seen_hour"])
                parts.append(
                    con.sql(
                        f"SELECT {', '.join(_KEYS)}, '{kind}' AS collection, '{table}' AS source,"
                        f" {recorded} AS recorded FROM stored WHERE did IN (SELECT did FROM synced)"
                    ).to_arrow_table()
                )
        nothing = ARROW_SCHEMAS["post_edits"].empty_table().select(_KEYS[:4])
        edits = [
            store.snapshot("post_edits", start, last).scan(start, last, _KEYS[:4]).read_all()
            for start, end in _spans(hours, timedelta(0), HOUR + REPEAT_WINDOW)
            if "post" in kinds and (last := min(end, max(hours[-1] + HOUR, through))) > start
        ]
        return Evidence(
            deletes, accounts, resent, pa.concat_tables([nothing, *edits]), pa.concat_tables(parts)
        )
    finally:
        con.close()


def judge(
    name: str,
    records: pa.Table,
    start: datetime,
    end: datetime,
    evidence: Evidence,
    *,
    before: pa.Table,
    through: datetime,
    hide_inactive: bool = False,
) -> pa.Table:
    """Decide which of ``records`` count, without their content: seen_at, seq, sent_again_at and edited_at.

    ``records`` are the ``keys`` of the rows seen in [start, end), and ``before`` the ``last_keys`` before
    ``start``. The purge does not hide the rows of inactive accounts, because those may come back.
    """
    con = duckdb.connect(config=DUCKDB)
    try:
        for table in ("deletes", "account_events", "resent", "edits", "sightings"):
            con.register(table, getattr(evidence, table))
        con.register("records", records)
        con.register("before", before)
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
                _HIDE_INACTIVE if hide_inactive else "",
                " ORDER BY k.seen_at, k.seq",
            ]
        )
        values = {
            "name": name,
            "kind": RECORDS[name],
            "through": through,
            "settled": through - RESYNC_SETTLES,
            "first_key": first_tid(to_us(start) - OLD_AFTER_US),
            "end_key": first_tid(to_us(end)),
        }
        return con.sql(query, params=values).to_arrow_table().cast(_KEPT)
    finally:
        con.close()


def content(stored: Snapshot, hour: datetime, kept: pa.Table, edits: Snapshot | None = None) -> pa.Table:
    """Return the full rows of one hour that ``judge`` kept, in order, with newer versions of posts applied.

    An hour is always read from one host, so ``seq`` identifies a row within it. ``edits`` is for posts.
    """
    schema = ARROW_SCHEMAS[stored.name]
    mine = kept.filter(
        pc.and_(pc.greater_equal(kept["seen_at"], hour), pc.less(kept["seen_at"], hour + HOUR))
    )
    if not mine.num_rows:
        return schema.empty_table()
    # Filtering while reading keeps only one copy of the hour in memory.
    wanted = ds.field("seq").isin(mine["seq"].combine_chunks())
    rows = stored.scan(hour, hour + HOUR, schema.names, wanted).read_all()
    if not rows["seq"].equals(mine["seq"]):
        rows, mine = rows.sort_by("seq"), mine.sort_by("seq")
    if not rows["seq"].equals(mine["seq"]):
        raise ValueError(f"rows of {stored.name} at {hour} changed while they were being read")
    rows = rows.set_column(
        schema.get_field_index("sent_again_at"), schema.field("sent_again_at"), mine["sent_again_at"]
    )
    edited = mine["edited_at"].is_valid()
    if edits is not None and pc.any(edited).as_py():
        newer = _newer_versions(edits, rows.filter(edited), mine.filter(edited), hour)
        rows = pa.concat_tables([rows.filter(pc.invert(edited)), newer]).sort_by("seq")
    return rows.cast(schema)


def _newer_versions(edits: Snapshot, rows: pa.Table, kept: pa.Table, hour: datetime) -> pa.Table:
    """Replace the content of a few posts with that of the edit named in ``kept``."""
    con = duckdb.connect(config=DUCKDB)
    try:
        con.register("posts", rows)
        con.register("kept", kept)
        con.register("edits", edits.rows(hour, hour + HOUR + REPEAT_WINDOW))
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


def _spans(
    hours: Sequence[datetime], before: timedelta, after: timedelta
) -> Iterator[tuple[datetime, datetime]]:
    """Join the periods [hour - before, hour + after) of sorted hours where they touch."""
    start = end = None
    for hour in hours:
        if start is None or end is None or hour - before > end:
            if start is not None and end is not None:
                yield start, end
            start = hour - before
        end = hour + after
    if start is not None and end is not None:
        yield start, end
