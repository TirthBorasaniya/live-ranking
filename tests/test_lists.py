import json
from pathlib import Path

import pytest

from live_ranking.feed import lists as ls
from live_ranking.objects import Folder
from tests.helpers import START


def entry(author: str, n: int, *languages: str, score: float = 1.0) -> ls.Entry:
    return ls.Entry(f"at://did:{author}/app.bsky.feed.post/{n}", score, languages)


ENTRIES = [
    entry("a", 0, "en"),
    entry("b", 1, "ja"),
    entry("c", 2, "en", "de"),
    entry("d", 3),
    entry("e", 4, "en"),
    entry("f", 5, "de"),
]


def composed(entries: list[ls.Entry] = ENTRIES, per_author: int = 2) -> ls.RankedList:
    return ls.compose(START, "popular-1", entries, per_author=per_author)


@pytest.fixture(autouse=True)
def _short_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ls, "ENOUGH", 1)


def ranks(
    ranked: ls.RankedList, languages: list[str], start: int, limit: int
) -> tuple[list[int], int | None]:
    page, following = ranked.page(languages, start, limit)
    return [rank for rank, _ in page], following


def test_pages_hold_each_matching_post_once_and_in_order() -> None:
    ranked = composed()
    assert ranks(ranked, ["en"], 0, 2) == ([0, 2], 4)
    assert ranks(ranked, ["en"], 4, 2) == ([4], None)
    assert ranks(ranked, ["de", "ja"], 0, 10) == ([1, 2, 5], None)
    assert ranks(ranked, [], 0, 10) == ([0, 1, 2, 3, 4, 5], None)
    assert ranks(ranked, [], 6, 10) == ([], None)


def test_languages_with_too_few_posts_show_all_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ranks(composed(), ["is"], 0, 3) == ([0, 1, 2], 3)
    monkeypatch.setattr(ls, "ENOUGH", 3)
    assert ranks(composed(), ["en"], 0, 10) == ([0, 2, 4], None)
    assert ranks(composed(), ["de"], 0, 10) == ([0, 1, 2, 3, 4, 5], None)
    assert ranks(composed(), ["de", "ja"], 0, 10) == ([1, 2, 5], None)


def test_an_author_gets_a_limited_number_of_places() -> None:
    ranked = composed([entry("a", n) for n in range(5)] + [entry("b", 9)])
    assert [post.uri[-1] for post in ranked.entries] == ["0", "1", "9"]


def test_the_version_names_the_content() -> None:
    assert composed().version == composed().version
    assert composed().version != composed(ENTRIES[1:]).version
    assert composed().version.startswith("20261103T10-")
    assert ls.VERSION.fullmatch(composed().version)


class Counting(Folder):
    reads = 0
    broken = False

    def read(self, key: str) -> bytes | None:
        self.reads += 1
        if self.broken:
            raise OSError("no answer")
        return super().read(key)


def test_a_published_list_comes_back_the_same(tmp_path: Path) -> None:
    ls.publish(Folder(tmp_path), composed())
    assert ls.Lists(Folder(tmp_path)).current() == composed()


def test_nothing_points_to_a_list_that_was_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = Folder(tmp_path)
    ls.publish(files, composed())
    real = Folder.write

    def full(self: Folder, key: str, data: bytes) -> None:
        if "versions" in key:
            raise OSError("no space")
        real(self, key, data)

    monkeypatch.setattr(Folder, "write", full)
    with pytest.raises(OSError, match="no space"):
        ls.publish(files, composed(ENTRIES[:2]))
    assert ls.Lists(files).current() == composed()


def test_looks_for_a_newer_list_once_a_minute(tmp_path: Path) -> None:
    files, now = Counting(tmp_path), [0.0]
    lists = ls.Lists(files, clock=lambda: now[0])
    with pytest.raises(ls.NoList):
        lists.current()
    first, second = composed(), composed(ENTRIES[:3])
    ls.publish(files, first)
    now[0] = 61
    assert lists.current() == first
    reads = files.reads
    ls.publish(files, second)
    now[0] = 100
    assert lists.current() == first
    assert files.reads == reads
    now[0] = 122
    assert lists.current() == second
    assert lists.version(first.version) == first, "a visit that began with the old list can go on"


def test_the_last_good_list_stays_when_storage_fails(tmp_path: Path) -> None:
    files, now = Counting(tmp_path), [0.0]
    lists = ls.Lists(files, clock=lambda: now[0])
    ls.publish(files, composed())
    lists.current()
    now[0], files.broken = 1000, True
    assert lists.current() == composed()


def test_a_visit_goes_on_with_the_newest_list_if_its_own_cannot_be_read(tmp_path: Path) -> None:
    class Forbidding(Folder):
        def read(self, key: str) -> bytes | None:
            if "20250101" in key:
                raise PermissionError("AccessDenied")
            return super().read(key)

    files = Forbidding(tmp_path)
    ls.publish(files, composed())
    lists = ls.Lists(files)
    for version in ("20250101T00-00000000", "20250202T00-00000000", None, composed().version):
        assert lists.of_visit(version) == composed()


def test_a_pointer_to_a_missing_or_damaged_list_does_not_end_the_service(tmp_path: Path) -> None:
    files, now = Folder(tmp_path), [0.0]
    lists = ls.Lists(files, clock=lambda: now[0])
    ls.publish(files, composed())
    lists.current()
    for pointer in ({"version": "20260101T00-00000000"}, {"version": "../../secrets"}, {}):
        files.write(ls.CURRENT, json.dumps(pointer).encode())
        now[0] += 100
        assert lists.current() == composed()


def test_only_a_version_can_be_asked_for(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="version"):
        ls.Lists(Folder(tmp_path)).version("../current")
