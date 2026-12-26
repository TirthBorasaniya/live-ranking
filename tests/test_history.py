import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from live_ranking.feed.history import History, Reaction, Shown
from live_ranking.objects import Folder

KEY = b"k" * 32
AT = datetime(2026, 11, 3, 23, 59, 59, 250_000, tzinfo=UTC)
PAGE = Shown("20261103T10-00000000", "popular-1", ["en"], [(0, "at://a"), (4, "at://b")])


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
        "list": "20261103T10-00000000",
        "algorithm": "popular-1",
        "languages": ["en"],
        "posts": [[0, "at://a"], [4, "at://b"]],
    }


def test_nothing_stored_names_the_account(files: Folder) -> None:
    history = History(files, KEY)
    history.shown("did:plc:reader", AT, "f" * 32, PAGE)
    history.reacted("did:plc:reader", AT, [Reaction("seen", "at://a", "f" * 32)])
    stored = [(item.key.encode(), files.read(item.key) or b"") for item in files.items("readers/")]
    assert len(stored) == 2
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
    assert history.forget(["did:plc:a", "did:plc:never-seen"]) == 1
    left = {item.key.split("/")[1] for item in files.items("readers/")}
    assert left == {history.code("did:plc:b")}
    assert history.forget(["did:plc:a"]) == 0
