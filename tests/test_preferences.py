"""Mixed visits have to find a list that readers like more, and none if there is none."""

import json
import random
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from live_ranking import cli
from live_ranking.events import TID_ALPHABET as LETTERS
from live_ranking.feed.preferences import ENOUGH, answer, compare
from live_ranking.feed.visits import OWN, POPULAR, take_turns
from live_ranking.objects import Folder
from tests.test_personal_feed import Coin, Feeds, posts, uri
from tests.tokens import Reader

SEEN, LIKE = "app.bsky.feed.defs#interactionSeen", "app.bsky.feed.defs#interactionLike"


def visits(folder: Path, *, favour: float, readers: int, seed: int) -> Feeds:
    """Let made-up readers open the feed three times each, and like some of the first posts.

    ``favour`` is the share of the readers who like the posts of their own list six times as often as popular
    ones. The others like the popular ones six times as often. Five posts are on both lists.
    """
    draw = random.Random(seed)
    feeds = Feeds(folder, random.Random(seed))
    feeds.publish()
    own = [uri("p", n * 3) if n % 12 == 0 else uri("q", n) for n in range(60)]
    feeds.ranker.posts = own
    popular = {uri("p", n) for n in range(100)}
    for number in range(readers):
        reader = Reader(LETTERS[number % 32])
        reader.did = f"did:plc:{LETTERS[number // 32]}{LETTERS[number % 32]}".ljust(32, "z")
        feeds.accounts.readers[reader.did] = reader
        likes_own = draw.random() < favour
        for _ in range(3):
            page = feeds.ask(by=reader, limit="30")
            looked_at = posts(page)[: 1 + int(draw.expovariate(1 / 15))]
            favourites = set(own) if likes_own else popular
            liked = [post for post in looked_at if draw.random() < (0.3 if post in favourites else 0.05)]
            feeds.report(page, *looked_at, by=reader)
            feeds.report(page, *liked, by=reader, event=LIKE)
    return feeds


@pytest.mark.parametrize(("favour", "expected"), [(0.65, "personal"), (0.35, "popular"), (0.5, "open")])
def test_a_planted_winner_is_found_and_no_other(tmp_path: Path, favour: float, expected: str) -> None:
    feeds = visits(tmp_path, favour=favour, readers=300, seed=1)
    found = compare(feeds.files)
    assert found["answer"] == expected, found
    share = found["share_who_favour_personal"]
    assert share["low"] < favour < share["high"]
    assert 400 < found["mixed_visits"] < 500, "about half of 900"
    assert 200 < sum(found["readers_who_favour"].values()) <= found["readers"] < 300
    seen = found["posts_seen"]
    assert seen["personal"] == pytest.approx(seen["popular"], rel=0.05), "both have the same chances"


def test_only_likes_in_mixed_visits_count_and_each_only_once(tmp_path: Path) -> None:
    feeds = Feeds(tmp_path, random.Random(4))
    feeds.publish()
    counted: Counter[str] = Counter()
    for _ in range(12):
        page = feeds.ask(limit="10")
        (visit,) = [each for each in feeds.log("list") if each["list"].endswith(page["reqId"])]
        for _ in range(2):
            feeds.report(page, *posts(page)[:3], event=LIKE)
        feeds.report(page, uri("z", 1), event=LIKE)
        feeds.report({"reqId": "0" * 32}, posts(page)[5], event=LIKE)
        counted.update(name for name, _ in visit["turns"][:3] if visit["mixed"])
        second = feeds.ask(limit="10", cursor=page["cursor"])
        feeds.report(second, posts(second)[0], event=LIKE)
        counted.update([visit["turns"][10][0]] if visit["mixed"] else [])
        feeds.now += 25 * 3600
    found = compare(feeds.files)
    assert found["likes"] == {"personal": counted["personal"], "popular": counted["popular"]}
    assert 10 < sum(counted.values()) < 48
    assert (found["readers"], found["answer"], found["readers_missing"]) == (1, "too early", ENOUGH - 1)
    assert compare(Folder(tmp_path / "empty"))["readers"] == 0


def test_a_post_on_both_lists_counts_for_the_one_that_brought_it(tmp_path: Path) -> None:
    feeds = Feeds(tmp_path, Coin(0.4))  # every visit is mixed, and the reader's own list goes first
    feeds.publish()
    feeds.ranker.posts = [uri("q", 0), uri("q", 1), uri("p", 0), uri("p", 1)]
    page = feeds.ask(limit="10")
    assert posts(page)[:4] == [uri("q", 0), uri("p", 0), uri("q", 1), uri("p", 1)]
    feeds.report(page, uri("p", 0), event=LIKE)
    assert compare(feeds.files)["likes"] == {"personal": 0, "popular": 1}


def test_the_command_names_nobody(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    feeds = visits(tmp_path, favour=0.5, readers=3, seed=2)
    codes = feeds.files.folders("readers/")
    assert cli.main(["--data-dir", str(tmp_path), "preferences"]) == 0
    text = capsys.readouterr().out
    assert json.loads(text)["answer"] == "too early"
    assert len(codes) == 3
    assert not any(code in text for code in codes)
    assert "did:" not in text


def test_errors_are_as_rare_as_they_should_be() -> None:
    """200 readers find a list that 60% favour in 4 of 5 trials. Without a difference, 1 in 20 finds one."""
    draw = random.Random(1)

    def share_with_a_winner(favour: float, readers: int) -> float:
        wins = [sum(draw.random() < favour for _ in range(readers)) for _ in range(2000)]
        return sum(answer(own, readers - own)["answer"] == "personal" for own in wins) / len(wins)

    assert share_with_a_winner(0.6, 200) > 0.77
    assert share_with_a_winner(0.55, 800) > 0.77
    assert 2 * share_with_a_winner(0.5, 200) < 0.07
    assert answer(199, 0)["answer"] == "too early"


@given(st.lists(st.integers(0, 40), unique=True), st.lists(st.integers(0, 40), unique=True), st.randoms())
def test_both_lists_take_turns(own: list[int], popular: list[int], draw: random.Random) -> None:
    lists: dict[str, list[Any]] = {OWN: [str(n) for n in own], POPULAR: [str(n) for n in popular]}
    turns = take_turns(lists[OWN], lists[POPULAR], draw)
    mixed = [lists[name][place] for name, place in turns]
    assert len(set(mixed)) == len(mixed)
    for at in range(0, len(turns), 2):
        assert {name for name, _ in turns[at : at + 2]} == {OWN, POPULAR}, "one each in every round"
    for name, posts_of in lists.items():
        places = [place for each, place in turns if each == name]
        assert places == sorted(places)
        for number, place in enumerate(places):
            before = set(mixed[: turns.index((name, place))])
            skipped = posts_of[places[number - 1] + 1 if number else 0 : place]
            assert before.issuperset(skipped), "a post is passed over only if it is there already"
    left = [len({*posts_of} - {*mixed}) for posts_of in lists.values()]
    assert min(left) <= 1, "it ends when one of them has nothing new for the next round"


def test_neither_list_gains_from_its_place() -> None:
    """A reader who only cares for the place of a post likes posts of both lists equally often."""
    draw, liked = random.Random(1), Counter[str]()
    for _ in range(4000):
        own = [str(n) for n in draw.sample(range(60), 30)]
        popular = [str(n) for n in draw.sample(range(60), 30)]
        for at, (name, _) in enumerate(take_turns(own, popular, draw)[:30]):
            liked[name] += draw.random() < 0.5 / (1 + at)
    assert liked[OWN] / sum(liked.values()) == pytest.approx(0.5, abs=0.015)
