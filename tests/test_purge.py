import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from hypothesis import Phase, given, settings
from hypothesis import strategies as st

from live_ranking.events import LIKE, REPOST, Event, from_us, to_us
from live_ranking.storage.current import current
from live_ranking.storage.purge import RETENTION, StorageDamaged, purge, referenced_files, remove_unreferenced
from live_ranking.storage.schema import RECORDS
from live_ranking.storage.store import HOUR, Snapshot, Store, floor_hour
from tests.helpers import START, account, delete, post, reaction, tid, write, write_all
from tests.histories import histories
from tests.model import Model

T = to_us(START)
H = 3_600_000_000


def soon() -> datetime:
    """A moment after every file of the test was written."""
    return datetime.now(UTC) + timedelta(minutes=1)


def paths(store: Store, name: str) -> list[Path]:
    """Return every file under the table, whether or not the table still refers to it."""
    folder = Path(store.table(name).location().removeprefix("file://"))
    return sorted(path for path in folder.rglob("*") if path.is_file())


def hours_with(store: Store, name: str, hours: int) -> list[datetime]:
    """Return the first ``hours`` hours for which the table has files."""
    return sorted(store.snapshot(name, START, START + hours * HOUR).files)


def on_disk(store: Store, name: str = "posts") -> list[str]:
    """Read every data file under the table, whether or not the table still refers to it."""
    import pyarrow.parquet as pq

    files = [path for path in paths(store, name) if path.suffix == ".parquet"]
    return sorted(
        str(row.get("text", row["rkey"]))
        for path in files
        for row in pq.read_table(path, partitioning=None).to_pylist()
    )


def test_iceberg_alone_keeps_deleted_rows_on_storage_and_the_purge_does_not(store: Store) -> None:
    write_all(
        store,
        START,
        3,
        [
            post(1, T, "did:a", tid(T), "keep"),
            post(2, T + 1, "did:a", tid(T + 1), "gone"),
            delete(3, T + 2 * H, "did:a", tid(T + 1)),
        ],
    )
    now = START + 3 * HOUR
    first = purge(store, now=now)
    assert (first.rows_removed, first.files_removed) == ({"posts": 1}, 0)
    store.table("posts").maintenance.expire_snapshots().older_than(soon()).commit()
    assert "gone" in on_disk(store), "expiring snapshots is not enough"
    second = purge(store, now=now, remove_before=soon())
    assert on_disk(store) == ["keep"]
    assert second.files_removed > 0
    assert second.hours == 0


def test_likes_edits_and_both_versions_of_a_text_are_removed(store: Store) -> None:
    a, b = tid(T), tid(T + 1)
    events = [
        post(1, T, "did:a", a, "old text"),
        post(2, T + 1, "did:a", b, "never edited"),
        reaction(3, T + 2, "did:b", a, ("did:a", b)),
        post(4, T + H, "did:a", a, "second text", kind="update"),
        post(5, T + H + 1, "did:a", a, "third text", kind="update"),
        delete(6, T + H + 2, "did:b", a, "app.bsky.feed.like"),
    ]
    write_all(store, START, 2, events)
    report = purge(store, now=START + 2 * HOUR, remove_before=soon())
    assert on_disk(store) == ["never edited", "third text"]
    assert on_disk(store, "post_edits") == ["third text"]
    assert on_disk(store, "likes") == []
    assert (report.posts_edited, report.rows_removed) == (1, {"post_edits": 1, "likes": 1})


@pytest.mark.parametrize("part", range(5))
@settings(max_examples=8, deadline=None, phases=[Phase.explicit, Phase.reuse, Phase.generate])
@given(
    events=histories(max_steps=16, max_hours=60), cuts=st.lists(st.integers(1, 59), max_size=2, unique=True)
)
def test_purging_at_any_time_leaves_exactly_the_live_records(
    part: int, events: list[Event], cuts: list[int]
) -> None:
    model = Model()
    for event in events:
        model.apply(event)
    with tempfile.TemporaryDirectory(delete=False) as folder, Store.local(Path(folder) / "data") as store:
        done = 0
        for cut in [*sorted(cuts), 60]:
            start, end = START + HOUR * done, START + HOUR * cut
            write_all(
                store, start, cut - done, [e for e in events if start <= floor_hour(from_us(e.seen_us)) < end]
            )
            purge(store, now=end, everything=True, remove_before=soon())
            done = cut
        through = START + HOUR * 60
        expected = {
            "posts": model.live("post", to_us(through), hide_inactive=False),
            "likes": model.live("like", to_us(through), hide_inactive=False),
            "post_edits": model.live_edits(to_us(through), hide_inactive=False),
        }
        for name in expected:
            stored = store.table(name).scan().to_arrow().to_pylist()
            found = {
                (r["did"], r["rkey"]): (
                    to_us(r["seen_at"]),
                    r.get("text", ""),
                    to_us(r["edited_at"]) if r.get("edited_at") else None,
                )
                for r in stored
            }
            assert len(found) == len(stored)
            assert found == expected[name]
        for table in store.tables():
            kept = {store.key(location) for location in referenced_files(table)}
            assert store.files(table).keys() == kept


def resync_after(hours: int) -> tuple[str, list[Event]]:
    """A post, then a resync some hours later that sends it again."""
    key, at = tid(T), T + hours * H
    return key, [
        post(1, T, "did:a", key, "one"),
        Event(2, at, "did:a", "sync"),
        post(3, at + 1, "did:a", key, "one"),
    ]


def test_a_record_confirmed_by_a_resync_survives_the_removal_of_its_repeat(store: Store) -> None:
    _, events = resync_after(8)
    write_all(store, START, 9, events)
    purge(store, now=START + 9 * HOUR, remove_before=soon())
    assert on_disk(store) == ["one"], "the repeat is removed before the resync has settled"
    write_all(store, START + 9 * HOUR, 51, [])
    for day in (1, 2):
        purge(store, now=START + 60 * HOUR + timedelta(days=day), everything=True, remove_before=soon())
        assert on_disk(store) == ["one"]
    row = store.table("posts").scan().to_arrow().to_pylist()[0]
    assert (to_us(row["seen_at"]), to_us(row["sent_again_at"])) == (T, T + 8 * H + 1)


def test_a_repeat_stays_until_the_first_row_carries_the_evidence(store: Store) -> None:
    _, events = resync_after(20)
    write_all(store, START, 10, events[:1])
    purge(store, now=START + 10 * HOUR)
    write_all(store, START + 10 * HOUR, 11, events[1:])

    def rows() -> int:
        return len(store.table("posts").scan().to_arrow())

    purge(store, now=START + 22 * HOUR)
    assert rows() == 2, "the first row was not due, so nothing records that the resync confirmed it"
    assert current(store, "posts", START, START + 21 * HOUR, through=START + 21 * HOUR).num_rows == 1
    write_all(store, START + 21 * HOUR, 39, [])
    for hours in (31, 51, 72, 96):
        purge(store, now=START + hours * HOUR)
    assert rows() == 1
    assert current(store, "posts", START, START + HOUR, through=START + 60 * HOUR).num_rows == 1


def test_evidence_is_used_before_it_expires(store: Store) -> None:
    key, at = tid(T), T + 30 * H
    write_all(
        store,
        START,
        31,
        [
            post(1, T, "did:a", key, "one"),
            Event(2, at, "did:a", "sync"),
            post(3, at + 1, "did:a", key, "one"),
        ],
    )
    write_all(store, START + 31 * HOUR, 20 * 24 - 31, [])
    purge(store, now=START + timedelta(days=20), remove_before=soon())
    assert hours_with(store, "resent", 61) == []
    assert on_disk(store) == ["one"]
    purge(store, now=START + timedelta(days=20), everything=True, remove_before=soon())
    assert on_disk(store) == ["one"]


def test_evidence_is_kept_while_an_hour_still_waits_for_it(store: Store) -> None:
    kept, gone, at = tid(T), tid(T + 1), T + 30 * H
    events = [
        post(1, T, "did:a", kept, "one"),
        post(2, T + 1, "did:a", gone, "deleted unseen"),
        Event(3, at, "did:a", "sync"),
        post(4, at + 1, "did:a", kept, "one"),
    ]
    write_all(store, START, 20 * 24, events)
    now, ticks = START + timedelta(days=20), iter(range(0, 10**9, 1000))
    # Out of time after the first hours. The ones after them still need what was sent again 19 days ago.
    first = purge(store, now=now, budget=timedelta(seconds=1), clock=lambda: next(ticks))
    assert first.hours_left > 0
    assert len(hours_with(store, "resent", 61)) == 1
    purge(store, now=now, remove_before=soon())
    assert hours_with(store, "resent", 61) == []
    assert on_disk(store) == ["one"]


def test_a_long_backlog_is_worked_off_in_steps(store: Store) -> None:
    early, late = tid(T), tid(T + 1)
    events = [
        post(1, T, "did:a", early, "deleted after three days"),
        post(2, T + 1, "did:a", late, "deleted after four weeks"),
        delete(3, T + 72 * H, "did:a", early),
        delete(4, T + 28 * 24 * H, "did:a", late),
    ]
    write_all(store, START, 30 * 24, events)
    now, runs = START + timedelta(days=30), 0
    while any(entry.purged_at is None for entry in store.ledger().values()):
        through = {entry.purged_through for entry in store.ledger().values()}
        purge(store, now=now, remove_before=soon())
        assert through != {entry.purged_through for entry in store.ledger().values()}, "no progress"
        runs += 1
        if runs == 1:
            assert on_disk(store) == ["deleted after four weeks"]
    assert (runs, on_disk(store)) == (3, [])


def test_evidence_is_read_once_however_many_hours_are_due(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    hours = 48
    events = [post(n + 1, T + n * H, "did:a", tid(T + n * H), "text") for n in range(hours)]
    events += [delete(100 + n, T + (hours - 1) * H + n, "did:a", tid(T + n * H)) for n in range(1, hours, 2)]
    write_all(store, START, hours, events)
    opened: list[str] = []
    real = Snapshot.rows

    def counted(self: Snapshot, start: datetime, end: datetime) -> Any:
        opened.extend(self.name for hour, files in self.files.items() if start <= hour < end for _ in files)
        return real(self, start, end)

    monkeypatch.setattr(Snapshot, "rows", counted)
    report = purge(store, now=START + hours * HOUR)
    assert report.hours == hours
    assert opened.count("deletes") == 1, "one file with deletes, opened once"
    assert opened.count("posts") <= 3 * hours


def test_an_hour_from_the_archive_needs_only_later_deletes_but_every_takedown(store: Store) -> None:
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    first = now - timedelta(days=40)
    base, keys = to_us(first), [tid(to_us(first) + n) for n in range(4)]
    events = [post(n + 1, base + n, f"did:{n}", key, f"text {n}") for n, key in enumerate(keys)]
    # The archive never holds a record together with a delete this old. If it did, the row would show here.
    events += [delete(5, base + H, "did:0", keys[0]), account(6, base + H + 1, "did:1", "takendown")]
    events += [delete(7, to_us(now) - 5 * H, "did:2", keys[2])]
    write_all(store, first, 40 * 24, events)
    store.update_ledger(lambda ledger: {h: replace(e, source="archive") for h, e in ledger.items()})
    purge(store, now=now, remove_before=soon())
    assert on_disk(store) == ["text 0", "text 3"]
    assert store.ledger()[first].purged_through == now


def test_purging_twice_changes_nothing(store: Store) -> None:
    write_all(store, START, 2, [post(1, T, "did:a", tid(T), "one"), delete(2, T + H, "did:a", tid(T))])
    purge(store, now=START + 2 * HOUR, remove_before=soon())
    before = {table.name(): table.metadata_location for table in store.tables()}
    again = purge(store, now=START + 2 * HOUR, everything=True, remove_before=soon())
    assert (again.partitions_rewritten, again.rows_removed) == (0, {})
    changed = {name for name in before if before[name] != store.table(name[-1]).metadata_location}
    assert changed <= {("bluesky", "hours")}


def test_deletes_after_a_missing_hour_wait_until_it_is_filled(store: Store) -> None:
    key = tid(T)
    write_all(store, START, 1, [post(1, T, "did:a", key, "one")])
    write_all(store, START + 2 * HOUR, 1, [delete(5, T + 2 * H, "did:a", key)])
    purge(store, now=START + 3 * HOUR)
    assert store.ledger()[START].purged_through == START + HOUR
    assert store.table("posts").scan().to_arrow().num_rows == 1
    write_all(store, START + HOUR, 1, [])
    purge(store, now=START + 24 * HOUR)
    assert store.ledger()[START].purged_through == START + 3 * HOUR
    assert store.table("posts").scan().to_arrow().num_rows == 0


def test_recent_hours_are_due_daily_and_older_ones_weekly(store: Store) -> None:
    write_all(store, START, 1, [post(1, T, "did:a", tid(T), "one")])
    day = timedelta(days=1)
    purged = [n for n in range(30) if purge(store, now=START + HOUR + day * n).hours]
    assert purged == [0, 1, 2, 3, 4, 5, 6, 13, 20, 27]


def test_data_past_retention_is_removed_from_storage(store: Store) -> None:
    old = post(2, T + 1, "did:b", tid(T - 30 * H), "sent again")
    write_all(
        store, START, 2, [post(1, T, "did:a", tid(T), "one"), old, post(3, T + H, "did:a", tid(T + H), "two")]
    )
    write_all(store, START + 2 * HOUR, 15 * 24 - 2, [])
    purge(store, now=START + timedelta(days=15), remove_before=soon())
    assert hours_with(store, "resent", 2) == []
    assert on_disk(store) == ["one", "two"]
    purge(store, now=START + RETENTION + HOUR, remove_before=soon())
    assert on_disk(store) == ["two"]
    assert min(store.ledger()) == START + HOUR


def test_a_purge_that_runs_out_of_time_is_continued_by_the_next(store: Store) -> None:
    keys = [tid(T + n * H) for n in range(24)]
    events = [post(n + 1, T + n * H, "did:a", key, f"text {n:02}") for n, key in enumerate(keys)]
    write_all(
        store,
        START,
        25,
        [*events, *(delete(100 + n, T + 24 * H + n, "did:a", keys[n]) for n in range(0, 24, 2))],
    )
    now, ticks = START + 25 * HOUR, iter(range(0, 10_000, 100))
    first = purge(store, now=now, budget=timedelta(seconds=450), clock=lambda: next(ticks))
    assert 0 < first.hours < 25
    assert first.hours + first.hours_left == 25
    second = purge(store, now=now, remove_before=soon())
    assert (second.hours, second.hours_left) == (first.hours_left, 0)
    assert on_disk(store) == [f"text {n:02}" for n in range(1, 24, 2)]


def test_new_files_are_left_alone(store: Store) -> None:
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    count = len(paths(store, "posts"))
    assert remove_unreferenced(store, store.table("posts"), older_than=datetime.now(UTC) - HOUR) == (0, 0)
    assert len(paths(store, "posts")) == count


def test_a_missing_file_stops_all_removal(store: Store) -> None:
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    write(store, START, [post(1, T, "did:a", tid(T), "one")])
    ((used,),) = store.snapshot("posts", START, START + HOUR).files.values()
    Path(used).rename(Path(used).with_suffix(".lost"))
    before = paths(store, "posts")
    with pytest.raises(StorageDamaged):
        remove_unreferenced(store, store.table("posts"), older_than=soon())
    assert set(before) <= set(paths(store, "posts"))


def test_every_table_of_records_is_purged() -> None:
    assert set(RECORDS) == {"posts", "post_edits", "likes", "reposts"}


def test_the_collector_can_store_hours_while_a_purge_runs(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In every step of the purge, another job stores an hour between the reading and the commit."""

    def activity(hour: int) -> list[Event]:
        at, seq, mine = T + hour * H, 100 * hour, ("did:a", tid(T + hour * H))
        return [
            post(seq + 1, at, *mine, f"kept {hour}"),
            post(seq + 2, at + 1, "did:b", tid(at + 1), f"theirs {hour}"),
            *(
                reaction(seq + 3 + n, at + 2 + n, "did:b", tid(at + 2 + n), mine, kind=kind)
                for n, kind in enumerate((LIKE, REPOST))
            ),
            post(seq + 5, at + 5, *mine, f"kept {hour}", kind="update"),
        ]

    removals = [Event(200, T + 2 * H, "did:b", "account", active=False, status="deleted")]
    write_all(store, START, 3, [*activity(0), *activity(1), *removals])
    real = store.replace_hours
    stored: list[int] = []

    def interrupted(name: str, hours: list[datetime], rows: Iterable[tuple[datetime, pa.Table]]) -> None:
        def then_another_hour() -> Iterator[tuple[datetime, pa.Table]]:
            yield from rows
            hour = 3 + len(stored)
            write(collector, START + hour * HOUR, activity(hour))
            stored.append(hour)

        real(name, hours, then_another_hour())

    monkeypatch.setattr(store, "replace_hours", interrupted)
    with Store.local(tmp_path / "data") as collector:
        report = purge(store, now=START + 3 * HOUR, remove_before=soon())
    assert stored == [3, 4, 5, 6], "one per table of records"
    assert report.rows_removed == {"posts": 2, "likes": 2, "reposts": 2}
    later = [f"{whose} {hour}" for whose in ("kept", "theirs") for hour in stored]
    assert on_disk(store) == sorted(["kept 0", "kept 1", *later])
    assert [entry.purged_at is not None for entry in store.ledger().values()] == [True] * 3 + [False] * 4


def test_an_hour_collected_again_during_its_purge_is_purged_next_time(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted = post(1, T, "did:a", tid(T), "gone")
    write_all(store, START, 2, [deleted, delete(2, T + H, "did:a", tid(T))])
    real = store.replace_hours

    def then_collected_again(
        name: str, hours: list[datetime], rows: Iterable[tuple[datetime, pa.Table]]
    ) -> None:
        real(name, hours, rows)
        if name == list(RECORDS)[-1]:
            with Store.local(tmp_path / "data") as collector:
                write(collector, START, [deleted])

    monkeypatch.setattr(store, "replace_hours", then_collected_again)
    purge(store, now=START + 2 * HOUR, remove_before=soon())
    assert (on_disk(store), store.ledger()[START].purged_at) == (["gone"], None)
    monkeypatch.undo()
    purge(store, now=START + 2 * HOUR, remove_before=soon())
    assert on_disk(store) == []


def test_an_hour_collected_again_counts_as_not_purged_even_if_the_write_is_cut_short(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted = post(1, T, "did:a", tid(T), "gone")
    write_all(store, START, 61, [deleted, delete(2, T + H, "did:a", tid(T))])
    purge(store, now=START + 61 * HOUR, remove_before=soon())
    assert on_disk(store) == []
    real = store.replace_hours

    def cut_short(name: str, hours: list[datetime], rows: Iterable[tuple[datetime, pa.Table]]) -> None:
        if name != "posts":
            raise OSError("no space left on device")
        real(name, hours, rows)

    monkeypatch.setattr(store, "replace_hours", cut_short)
    with pytest.raises(OSError, match="no space"):
        write(store, START, [deleted])
    monkeypatch.undo()
    assert on_disk(store) == ["gone"]
    purge(store, now=START + 61 * HOUR, everything=True, remove_before=soon())
    assert on_disk(store) == []
