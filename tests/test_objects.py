"""Both kinds of storage must behave the same."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import boto3
import pytest
from moto import mock_aws

from live_ranking import objects as o


@pytest.fixture(params=["folder", "bucket"])
def files(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[o.Objects]:
    if request.param == "folder":
        yield o.Folder(tmp_path)
        return
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="files")
        yield o.Bucket("files", client)


def test_content_comes_back_and_can_be_replaced(files: o.Objects) -> None:
    assert files.read("a/b.json") is None
    files.write("a/b.json", b"one")
    files.write("a/b.json", b"two")
    assert files.read("a/b.json") == b"two"


def test_lists_what_is_below_a_prefix(files: o.Objects) -> None:
    for key in ("a/1", "a/b/2", "ab/3"):
        files.write(key, b"xyz")
    found = {item.key: item for item in files.items("a/")}
    assert found.keys() == {"a/1", "a/b/2"}
    assert found["a/1"].size == 3
    assert abs(found["a/1"].changed_at - datetime.now(UTC)) < timedelta(minutes=1)
    assert list(files.items("nothing/")) == []


def test_folders_are_the_names_directly_below(files: o.Objects) -> None:
    for key in ("r/x/1", "r/x/2", "r/y/z/3", "r/file"):
        files.write(key, b"")
    assert sorted(files.folders("r/")) == ["x", "y"]
    assert files.folders("none/") == []
    files.remove(["r/x/1", "r/x/2"])
    assert files.folders("r/") == ["y"]


def test_removes_any_number_of_keys(files: o.Objects, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(o, "DELETE_BATCH", 3)
    keys = [f"a/{n}" for n in range(8)]
    for key in keys:
        files.write(key, b"")
    files.remove([*keys[:7], "a/never there"])
    assert [item.key for item in files.items("a/")] == ["a/7"]
    files.remove([])


def test_a_refused_removal_is_an_error() -> None:
    class Refusing:
        def delete_objects(self, **_: object) -> dict[str, object]:
            return {"Errors": [{"Key": "a", "Code": "AccessDenied"}]}

    with pytest.raises(OSError, match="AccessDenied"):
        o.Bucket("files", cast(Any, Refusing())).remove(["a"])


def test_local_files_are_never_half_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = o.Folder(tmp_path)
    files.write("list.json", b"old")

    def cut_short(path: Path, data: bytes) -> int:
        with path.open("wb") as file:
            file.write(data[:2])
        raise OSError("no space left on device")

    monkeypatch.setattr(Path, "write_bytes", cut_short)
    with pytest.raises(OSError, match="no space"):
        files.write("list.json", b"new content")
    assert files.read("list.json") == b"old"
