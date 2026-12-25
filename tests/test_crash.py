"""Kills a real process at every step of a write and of a purge, then checks that running again repairs it."""

import multiprocessing
import os
import signal
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.fs as pafs
import pytest

from live_ranking.events import Event, to_us
from live_ranking.storage.purge import purge
from live_ranking.storage.schema import SCHEMAS
from live_ranking.storage.store import HOUR, Store, list_files
from tests.helpers import START, delete, post, reaction, tid, write, write_all

T = to_us(START)
H = 3_600_000_000
EVENTS = [
    post(1, T, "did:a", tid(T), "keep"),
    post(2, T + 1, "did:a", tid(T + 1), "deleted later"),
    post(3, T + 2, "did:a", tid(T + 2), "edited later"),
    reaction(4, T + 3, "did:b", tid(T + 3), ("did:a", tid(T))),
    reaction(5, T + 4, "did:b", tid(T + 4), ("did:a", tid(T)), kind="app.bsky.feed.repost"),
]
LATER = [
    delete(6, T + H, "did:a", tid(T + 1)),
    post(7, T + H + 1, "did:a", tid(T + 2), "new text", kind="update"),
    delete(8, T + H + 2, "did:b", tid(T + 3), "app.bsky.feed.like"),
]


def die_after(owner: Any, method: str, calls: int) -> None:
    """Let ``method`` work ``calls`` times, then kill the process where a power cut would."""
    real, count = getattr(owner, method), 0

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        nonlocal count
        if count == calls:
            os.kill(os.getpid(), signal.SIGKILL)
        count += 1
        return real(*args, **kwargs)

    setattr(owner, method, wrapped)


def write_and_die(root: str, method: str, calls: int) -> None:
    with Store.local(Path(root)) as store:
        die_after(Store, method, calls)
        write(store, START, EVENTS)


def purge_and_die(root: str, method: str, calls: int) -> None:
    with Store.local(Path(root)) as store:
        if method == "delete_file":
            real = pafs.LocalFileSystem

            class Dying(real):  # type: ignore[misc, valid-type]
                left = calls

                def delete_file(self, path: str) -> None:
                    if Dying.left == 0:
                        os.kill(os.getpid(), signal.SIGKILL)
                    Dying.left -= 1
                    super().delete_file(path)

            pafs.LocalFileSystem = Dying
        else:
            die_after(Store, method, calls)
        purge(store, now=START + 2 * HOUR, remove_before=datetime.now(UTC) + timedelta(minutes=1))


def run_until_killed(target: Callable[..., None], *args: Any) -> None:
    child = multiprocessing.get_context("spawn").Process(target=target, args=args)
    child.start()
    child.join(60)
    assert child.exitcode == -signal.SIGKILL, "the child was meant to die at this step"


def content(store: Store) -> dict[str, list[dict[str, Any]]]:
    return {
        name: sorted(store.table(name).scan().to_arrow().to_pylist(), key=lambda row: row["seq"])
        for name in SCHEMAS
    }


@pytest.fixture(scope="module")
def expected(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    with Store.local(tmp_path_factory.mktemp("clean")) as store:
        write(store, START, EVENTS)
        written = content(store)
        write_all(store, START + HOUR, 1, LATER)
        purge(store, now=START + 2 * HOUR, remove_before=datetime.now(UTC) + timedelta(minutes=1))
        return {"written": written, "purged": content(store)}


@pytest.mark.parametrize(
    ("method", "calls"),
    [*(("replace_hours", n) for n in range(len(SCHEMAS))), ("update_ledger", 0), ("update_ledger", 1)],
)
def test_a_write_killed_at_any_step_is_redone(
    tmp_path: Path, expected: dict[str, Any], method: str, calls: int
) -> None:
    root = tmp_path / "data"
    run_until_killed(write_and_die, str(root), method, calls)
    with Store.local(root) as store:
        assert store.ledger() == {}, "a half-written hour must not count as complete"
        write(store, START, EVENTS)
        assert content(store) == expected["written"]
        assert list(store.ledger()) == [START]


PURGE_STEPS = [
    ("replace_hours", 0),
    ("replace_hours", 1),
    ("mark_purged", 0),
    ("tables", 0),
    ("delete_file", 0),
    ("delete_file", 1),
    ("delete_file", 9),
]


@pytest.mark.parametrize(("method", "calls"), PURGE_STEPS)
def test_a_purge_killed_at_any_step_is_finished_by_the_next(
    tmp_path: Path, expected: dict[str, Any], method: str, calls: int
) -> None:
    root = tmp_path / "data"
    with Store.local(root) as store:
        write(store, START, EVENTS)
        write_all(store, START + HOUR, 1, LATER)
    run_until_killed(purge_and_die, str(root), method, calls)
    with Store.local(root) as store:
        purge(store, now=START + 2 * HOUR, remove_before=datetime.now(UTC) + timedelta(minutes=1))
        assert content(store) == expected["purged"]
        posts = [
            info.path
            for info in list_files(store.table("posts").location())
            if info.path.endswith(".parquet")
        ]
        assert len(posts) == 1
        assert all(entry.purged_through == START + 2 * HOUR for entry in store.ledger().values())


def test_the_events_cover_every_record_table() -> None:
    kinds = {(event.kind, event.collection) for event in [*EVENTS, *LATER] if isinstance(event, Event)}
    assert len(kinds) == 6
