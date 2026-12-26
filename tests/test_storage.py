import stat
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest
from pyiceberg.exceptions import CommitFailedException, ValidationException
from pyiceberg.schema import Schema

from live_ranking.events import to_us
from live_ranking.jobs import entry_for
from live_ranking.rows import ARROW_SCHEMAS, HourRows
from live_ranking.storage.schema import PROPERTIES, SCHEMAS
from live_ranking.storage.store import (
    HOUR,
    Ledger,
    StorageFull,
    Store,
    floor_hour,
    horizon,
    missing_hours,
)
from tests.helpers import START, delete, post, reaction, tid, write

T = to_us(START)


def texts(store: Store) -> list[str]:
    return [row["text"] for row in store.table("posts").scan().to_arrow().to_pylist()]


def test_writing_an_hour_again_replaces_it(store: Store) -> None:
    events = [
        post(1, T, "did:a", tid(T), "one"),
        post(2, T + 1, "did:a", tid(T + 1), "two"),
        delete(3, T + 2, "did:b", "k"),
    ]
    write(store, START, events)
    write(store, START, events)
    assert texts(store) == ["one", "two"]
    assert [len(files) for files in store.snapshot("posts", START, START + HOUR).files.values()] == [1]
    write(store, START, events[:1])
    assert texts(store) == ["one"]
    assert store.snapshot("deletes", START, START + HOUR).files == {}
    assert (store.ledger()[START].posts, store.ledger()[START].deletes) == (1, 0)


def test_hours_do_not_affect_each_other(store: Store) -> None:
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    later = T + 3_600_000_000
    write(store, START + HOUR, [post(2, later, "did:a", tid(later), "two")])
    write(store, START, [post(1, T, "did:a", tid(T), "one again")])
    assert sorted(texts(store)) == ["one again", "two"]
    assert list(store.ledger()) == [START, START + HOUR]


def test_the_ledger_records_what_was_read(store: Store) -> None:
    write(store, START, [reaction(7, T, "did:a", tid(T), ("did:b", "k")), delete(9, T + 1, "did:a", "k")])
    entry = store.ledger()[START]
    assert (entry.first_seq, entry.last_seq, entry.events, entry.likes, entry.deletes, entry.posts) == (
        7,
        9,
        2,
        1,
        1,
        0,
    )
    assert (entry.source, entry.purged_at, entry.purged_through) == ("test", None, None)


def test_a_ledger_update_that_loses_a_race_starts_again(store: Store, tmp_path: Path) -> None:
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    calls = 0

    def change(ledger: Ledger) -> Ledger:
        nonlocal calls
        calls += 1
        if calls == 1:
            with Store.local(tmp_path / "data") as other:
                write(other, START + HOUR, [delete(1, T + 3_600_000_000, "did:a", "k")])
        rows = HourRows(START + 2 * HOUR)
        rows.add(delete(1, T + 7_200_000_000, "did:a", "k"))
        return ledger | {rows.hour: entry_for(rows, source="test", host="test", at=datetime.now(UTC))}

    store.update_ledger(change)
    assert calls == 2
    assert list(store.ledger()) == [START, START + HOUR, START + 2 * HOUR]


def test_two_jobs_storing_the_same_new_hour_do_not_store_it_twice(store: Store, tmp_path: Path) -> None:
    rows = HourRows(START)
    rows.add(post(1, T, "did:a", tid(T), "one"))
    table = rows.finish()["posts"]
    write(store, START - HOUR, [post(1, T - 3_600_000_000, "did:a", tid(T - 3_600_000_000), "earlier")])

    def while_another_job_stores_it() -> Iterator[tuple[datetime, pa.Table]]:
        with Store.local(tmp_path / "data") as other:
            other.replace_hours("posts", [START], [(START, table)])
        yield START, table

    with pytest.raises((CommitFailedException, ValidationException)):
        store.replace_hours("posts", [START], while_another_job_stores_it())
    assert sorted(texts(store)) == ["earlier", "one"]
    store.replace_hours("posts", [START], [(START, table)])
    assert sorted(texts(store)) == ["earlier", "one"]


def test_the_list_of_old_versions_stays_short(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_ranking.storage.store.KEEP_VERSIONS", timedelta(0))
    monkeypatch.setattr("live_ranking.storage.store.MAX_OLD_VERSIONS", 3)
    for n in range(12):
        write(store, START + n * HOUR, [post(1, T + n * 3_600_000_000, "did:a", tid(T), f"text {n}")])
        assert all(len(table.metadata.snapshots) <= 5 for table in store.tables())
    assert len(texts(store)) == 12


def test_versions_that_a_running_job_may_read_are_kept(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_ranking.storage.store.MAX_OLD_VERSIONS", 1)
    for n in range(4):
        write(store, START, [post(1, T, "did:a", tid(T), f"text {n}")])
    assert len(store.table("posts").metadata.snapshots) == 4


def test_marking_an_hour_purged_skips_one_collected_again_meanwhile(store: Store) -> None:
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    before = store.ledger()
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    store.mark_purged([START], START + HOUR, START + HOUR, judged=before)
    assert store.ledger()[START].purged_at is None
    store.mark_purged([START], START + HOUR, START + HOUR, judged=store.ledger())
    assert store.ledger()[START].purged_through == START + HOUR


def test_nothing_is_written_beyond_the_size_limit(tmp_path: Path) -> None:
    with Store.local(tmp_path / "data") as small:
        small.max_bytes = small.stored_bytes() + 1
        write(small, START, [post(1, T, "did:a", tid(T), "one")])
        with pytest.raises(StorageFull):
            write(small, START + HOUR, [delete(1, T + 3_600_000_000, "did:a", "k")])
        assert list(small.ledger()) == [START]


def test_the_size_limit_counts_what_was_written_since_the_files_were_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hour(store: Store, number: int) -> None:
        at = T + number * 3_600_000_000
        write(store, START + number * HOUR, [post(1, at, "did:a", tid(at), "one")])

    with Store.local(tmp_path / "data") as first:
        hour(first, 0)
        stored = first.stored_bytes()
    listed: list[int] = []
    real = Store.stored_bytes

    def counted(self: Store) -> int:
        listed.append(1)
        return real(self)

    monkeypatch.setattr(Store, "stored_bytes", counted)
    with Store.local(tmp_path / "data", max_bytes=stored + 1) as second:
        hour(second, 1)
        with pytest.raises(StorageFull):
            hour(second, 2)
    assert len(listed) == 1, "listing all files is slow on S3"


def test_storage_is_private(tmp_path: Path) -> None:
    with Store.local(tmp_path / "data"):
        assert stat.S_IMODE((tmp_path / "data").stat().st_mode) == 0o700


def test_metadata_holds_no_account_ids_or_text(store: Store) -> None:
    write(
        store,
        START,
        [post(1, T, "did:a", tid(T), "private words"), reaction(2, T + 1, "did:b", tid(T), ("did:a", "k"))],
    )
    for name in SCHEMAS:
        table = store.table(name)
        allowed = {table.schema().find_field(column).field_id for column in ("seen_hour", "seen_at")}
        for task in table.scan().plan_files():
            assert set(task.file.lower_bounds or {}) | set(task.file.upper_bounds or {}) <= allowed


def test_a_table_from_an_older_version_gets_the_new_columns_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = [post(1, T, "did:a", tid(T), "one")]
    fields = [field for field in SCHEMAS["posts"].fields if field.name != "sent_again_at"]
    old_arrow = ARROW_SCHEMAS["posts"].remove(ARROW_SCHEMAS["posts"].get_field_index("sent_again_at"))
    with monkeypatch.context() as older, Store.local(tmp_path / "data") as store:
        older.setitem(SCHEMAS, "posts", Schema(*fields))
        older.delitem(PROPERTIES, "write.metadata.metrics.column.seen_hour")
        rows = HourRows(START)
        rows.add(events[0])
        store.replace_hours("posts", [START], [(START, rows.finish()["posts"].select(old_arrow.names))])
        assert "sent_again_at" not in store.table("posts").schema().column_names
    with Store.local(tmp_path / "data") as store:
        later = T + 3_600_000_000
        write(store, START + HOUR, [post(2, later, "did:a", tid(later), "two")])
        found = store.stored("posts", START, START + 2 * HOUR)
        texts = sorted((row["text"], row["sent_again_at"]) for row in found.to_table().to_pylist())
        assert texts == [("one", None), ("two", None)]
        assert PROPERTIES.items() <= store.table("posts").properties.items()


def test_hour_arithmetic() -> None:
    ledger = dict.fromkeys([START, START + HOUR, START + 3 * HOUR])
    assert horizon(ledger, START) == START + 2 * HOUR
    assert horizon(ledger, START + 2 * HOUR) == START + 2 * HOUR
    assert missing_hours(ledger, START, START + 5 * HOUR) == [START + 2 * HOUR, START + 4 * HOUR]
    eastern = datetime.fromisoformat("2026-11-03T05:59:59-05:00")
    assert floor_hour(eastern) == START
    assert floor_hour(eastern).tzinfo is UTC
