from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from live_ranking.events import to_us
from live_ranking.feed import popular, upkeep
from live_ranking.feed.check import MODERATION, CheckFailed, PostCheck
from live_ranking.feed.history import History, Reaction
from live_ranking.feed.lists import Lists
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, account, post, reaction, tid, write

T = to_us(START)
H = 3_600_000_000


def fill_hour(store: Store, number: int, posts: int) -> None:
    """Store one hour with some posts, each liked by five accounts."""
    at, seq, events = T + number * H, 0, []
    for n in range(posts):
        author, key = f"did:plc:author{number}{n}", tid(at + n)
        events.append(post(seq := seq + 1, at + n, author, key, "text", langs=["en"]))
    for n in range(posts):
        for fan in range(5):
            moment = at + 1000 + 10 * n + fan
            target = (f"did:plc:author{number}{n}", tid(at + n))
            events.append(reaction(seq := seq + 1, moment, f"did:plc:fan{fan}", tid(moment), target))
    write(store, START + number * HOUR, events)


class Bluesky:
    """Knows every post, except those that are listed as gone."""

    def __init__(self) -> None:
        self.gone: set[str] = set()
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        uris = [uri for uri in request.url.params.get_list("uris") if uri not in self.gone]
        posts = [{"uri": uri, "labels": [], "author": {"labels": []}} for uri in uris]
        return httpx.Response(200, json={"posts": posts}, headers={"atproto-content-labelers": MODERATION})

    def check(self) -> PostCheck:
        return PostCheck(transport=httpx.MockTransport(self), sleep=lambda _: None)


def test_every_new_hour_gets_a_list_and_only_one(store: Store) -> None:
    bluesky = Bluesky()
    with pytest.raises(upkeep.NothingToShow):
        upkeep.refresh_list(store, bluesky.check())
    fill_hour(store, 0, posts=4)
    first = upkeep.refresh_list(store, bluesky.check())
    assert (first["published"], first["posts"]) == (True, 4)
    assert upkeep.refresh_list(store, bluesky.check())["published"] is False
    fill_hour(store, 1, posts=3)
    second = upkeep.refresh_list(store, bluesky.check())
    assert (second["published"], second["posts"]) == (True, 7)
    current = Lists(store.objects).current()
    assert current.as_of == START + 2 * HOUR
    assert "author1" in current.entries[0].uri, "newer likes count more"


def test_a_list_made_by_another_rule_is_replaced(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    fill_hour(store, 0, posts=2)
    upkeep.refresh_list(store, Bluesky().check())
    monkeypatch.setattr(popular, "ALGORITHM", "popular-2")
    assert upkeep.refresh_list(store, Bluesky().check())["published"] is True
    assert Lists(store.objects).current().algorithm == "popular-2"


def test_an_unchecked_list_is_never_published(store: Store) -> None:
    fill_hour(store, 0, posts=3)
    bluesky = Bluesky()
    upkeep.refresh_list(store, bluesky.check())
    good = Lists(store.objects).current()
    fill_hour(store, 1, posts=3)
    bluesky.down = True
    with pytest.raises(CheckFailed):
        upkeep.refresh_list(store, bluesky.check())
    assert Lists(store.objects).current() == good
    bluesky.down = False
    bluesky.gone = {
        f"at://did:plc:author{h}{n}/app.bsky.feed.post/{tid(T + h * H + n)}" for h in (0, 1) for n in range(3)
    }
    with pytest.raises(upkeep.NothingToShow):
        upkeep.refresh_list(store, bluesky.check())
    assert Lists(store.objects).current() == good


def test_posts_that_are_gone_on_bluesky_are_left_out(store: Store) -> None:
    fill_hour(store, 0, posts=3)
    bluesky = Bluesky()
    bluesky.gone = {f"at://did:plc:author01/app.bsky.feed.post/{tid(T + 1)}"}
    report = upkeep.refresh_list(store, bluesky.check())
    assert (report["posts"], report["dropped"]) == (2, {"gone": 1})
    assert not bluesky.gone & {entry.uri for entry in Lists(store.objects).current().entries}


def test_the_reading_history_of_deleted_accounts_is_removed(store: Store, tmp_path: Path) -> None:
    history = History(store.objects, b"k" * 32)
    readers = ["did:plc:deleted", "did:plc:takendown", "did:plc:paused", "did:plc:staying"]
    for reader in readers:
        history.reacted(reader, START, [Reaction("seen", "at://a", "0" * 32)])
    changes = [
        account(n + 1, T + n, reader, status)
        for n, (reader, status) in enumerate(
            zip(readers, ["deleted", "takendown", "deactivated"], strict=False)
        )
    ]
    write(store, START, changes)
    assert upkeep.forget_deleted_readers(store, history, START + HOUR + timedelta(minutes=5)) == 2
    left = set(store.objects.folders("readers/"))
    assert left == {history.code("did:plc:paused"), history.code("did:plc:staying")}
