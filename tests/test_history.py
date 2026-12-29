import json
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from live_ranking.feed.history import History, Reaction, Shown
from live_ranking.feed.lists import Entry
from live_ranking.feed.visits import OWN, POPULAR, Visit, named
from live_ranking.objects import Folder

KEY = b"k" * 32
AT = datetime(2026, 11, 3, 23, 59, 59, 250_000, tzinfo=UTC)
PAGE = Shown("popular-now", "20261103T10-00000000", "popular-1", ["en"], [(0, "at://a"), (4, "at://b")])


@pytest.fixture
def files(tmp_path: Path) -> Folder:
    return Folder(tmp_path)


def test_a_page_is_one_file_in_the_folder_of_its_reader(files: Folder) -> None:
    history = History(files, KEY)
    history.shown("did:plc:reader", AT, "f" * 32, PAGE)
    ((item),) = list(files.items("readers/"))
    code = history.code("did:plc:reader")
    assert item.key == f"readers/{code}/2026-11-03/235959250000-{'f' * 32}-shown.json"
    assert json.loads(files.read(item.key) or b"") == {
        "reader": code,
        "at": "2026-11-03T23:59:59.250+00:00",
        "request": "f" * 32,
        "feed": "popular-now",
        "reason": None,
        "list": "20261103T10-00000000",
        "algorithm": "popular-1",
        "languages": ["en"],
        "posts": [[0, "at://a"], [4, "at://b"]],
    }


def some_visit() -> Visit:
    own = tuple(Entry(f"at://did:x/app.bsky.feed.post/{n}", 9.5 - n, ()) for n in range(3))
    numbers = {"names": ["age", "shared_place"], "values": [[0.5, 1.0], [2.25, None], [3.0, 2.0]]}
    popular, turns = ("at://did:y/app.bsky.feed.post/1",), ((OWN, 0), (POPULAR, 0))
    return Visit(
        named(AT, "f" * 32), AT, "personal-1-abc", own, numbers, "20261103T10-00000000", popular, turns
    )


def test_nothing_stored_names_the_account(files: Folder) -> None:
    history = History(files, KEY)
    history.shown("did:plc:reader", AT, "f" * 32, PAGE)
    history.reacted("did:plc:reader", AT, [Reaction("seen", "at://a", "f" * 32)])
    history.keep("did:plc:reader", AT, "f" * 32, some_visit())
    stored = [(item.key.encode(), files.read(item.key) or b"") for item in files.items("readers/")]
    assert len(stored) == 3
    assert all(b"did:plc:reader" not in part for pair in stored for part in pair)


def test_codes_depend_on_the_key(files: Folder) -> None:
    one, other = History(files, KEY), History(files, b"o" * 32)
    assert one.code("did:plc:a") == one.code("did:plc:a") != other.code("did:plc:a")
    assert one.code("did:plc:a") != one.code("did:plc:b")
    with pytest.raises(ValueError, match="too short"):
        History(files, b"short")


def test_forgetting_removes_everything_about_a_reader_and_nothing_else(files: Folder) -> None:
    history = History(files, KEY)
    for reader in ("did:plc:a", "did:plc:b"):
        for day in (1, 2):
            history.shown(reader, AT.replace(day=day), "f" * 32, PAGE)
        history.reacted(reader, AT, [Reaction("less", "at://a", "f" * 32)])
        history.keep(reader, AT, "f" * 32, some_visit())
    assert history.forget(["did:plc:a", "did:plc:never-seen"]) == 1
    left = {item.key.split("/")[1] for item in files.items("readers/")}
    assert left == {history.code("did:plc:b")}
    assert history.forget(["did:plc:a"]) == 0


def test_a_visit_is_found_by_its_reader_only(files: Folder) -> None:
    history, visit = History(files, KEY), some_visit()
    history.keep("did:plc:a", AT.astimezone(timezone(timedelta(hours=5))), "f" * 32, visit)
    assert history.kept("did:plc:a", visit.name) == visit
    assert history.kept("did:plc:b", visit.name) is None
    assert history.kept("did:plc:a", named(AT, "e" * 32)) is None
    with pytest.raises(ValueError, match="not a visit"):
        history.kept("did:plc:a", "../../feed/popular/current")


def test_what_a_reader_saw_in_the_last_day_is_known(files: Folder) -> None:
    history, now = History(files, KEY), datetime(2026, 11, 4, 9, 30, tzinfo=UTC)
    for minutes, reader, posts in (
        (24 * 60 + 1, "did:plc:a", ["too old"]),
        (24 * 60 - 1, "did:plc:a", ["yesterday"]),
        (10, "did:plc:a", ["one", "two"]),
        (5, "did:plc:a", ["two"]),
        (5, "did:plc:b", ["of somebody else"]),
    ):
        reactions = [Reaction("seen", post, "f" * 32) for post in posts]
        history.reacted(reader, now - timedelta(minutes=minutes), reactions)
    history.shown("did:plc:a", now, "f" * 32, PAGE)
    assert history.seen("did:plc:a", now, within_s=5) == {"yesterday", "one", "two"}
    assert history.seen("did:plc:never-here", now, within_s=5) == set()


def test_the_newest_reports_count_if_there_is_no_time_for_all(
    files: Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = History(files, KEY)
    for minutes in range(100):
        history.reacted(
            "did:plc:a", AT - timedelta(minutes=minutes), [Reaction("seen", f"{minutes}", "f" * 32)]
        )
    read = files.read

    def slow(key: str) -> bytes | None:
        time.sleep(0.2)
        return read(key)

    monkeypatch.setattr(files, "read", slow)
    began = time.monotonic()
    seen = history.seen("did:plc:a", AT, within_s=0.5)
    assert time.monotonic() - began < 1.2
    assert 0 < len(seen) < 100
    assert seen == {f"{minutes}" for minutes in range(len(seen))}
