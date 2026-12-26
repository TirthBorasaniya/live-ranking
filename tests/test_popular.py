"""The ranking query must agree with a plain replay of the same rules."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from live_ranking.events import LIKE, POST, Event, to_us
from live_ranking.feed import popular
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, account, delete, post, reaction, tid
from tests.memory import MemoryStore

T = to_us(START)
H = 3_600_000_000
AS_OF = START + 24 * HOUR
READERS = [f"did:r{n}" for n in range(6)]


@dataclass
class Replay:
    """Follows the events one at a time and knows what counts at the end."""

    posts: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    removed: set[tuple[str, str]] = field(default_factory=set)
    likes: dict[tuple[str, str], tuple[tuple[str, str], int]] = field(default_factory=dict)
    inactive: set[str] = field(default_factory=set)

    def apply(self, event: Event) -> None:
        key = (event.did, event.rkey)
        if event.kind == "account":
            (self.inactive.discard if event.active else self.inactive.add)(event.did)
        elif event.kind == "delete" and event.collection == POST:
            self.removed.add(key)
        elif event.kind == "delete":
            self.likes.pop(key, None)
        elif event.collection == POST:
            self.posts[key] = dict(event.record or {})
        else:
            author, _, rkey = str((event.record or {})["subject"]["uri"]).removeprefix("at://").split("/")
            self.likes[key] = ((author, rkey), event.seen_us)

    def ranked(self, as_of_us: int, min_likers: int) -> dict[str, tuple[int, float]]:
        first: dict[tuple[str, str], dict[str, int]] = {}
        for (liker, _), (target, at) in self.likes.items():
            if liker != target[0] and liker not in self.inactive:
                likers = first.setdefault(target, {})
                likers[liker] = min(at, likers.get(liker, at))
        found = {}
        for (did, rkey), record in self.posts.items():
            likers = first.get((did, rkey), {})
            labels = {each["val"] for each in record.get("labels", {}).get("values", [])}
            hidden = "reply" in record or labels & set(popular.UNSAFE)
            if len(likers) < min_likers or (did, rkey) in self.removed or did in self.inactive or hidden:
                continue
            half_lives = [
                (as_of_us - at) / (popular.HALF_LIFE.total_seconds() * 1e6) for at in likers.values()
            ]
            found[f"at://{did}/{POST}/{rkey}"] = (len(likers), sum(0.5**age for age in half_lives))
        return found


@st.composite
def days(draw: Any) -> list[Event]:
    """Draw a day of posts, likes, undone likes, deletes and account changes, in order."""
    events: list[Event] = []
    posts: list[tuple[str, str]] = []
    likes: list[tuple[str, str]] = []
    now = T
    for _ in range(draw(st.integers(1, 40))):
        now += draw(st.integers(1, H))
        if now >= T + 24 * H:
            break
        seq, did, rkey = len(events) + 1, draw(st.sampled_from(READERS)), tid(now)
        action = draw(
            st.sampled_from(["post", "like", "like", "like", "like", "unlike", "delete", "account"])
        )
        if action == "post":
            extra: dict[str, Any] = {
                "langs": draw(st.lists(st.sampled_from(["en", "pt-BR", "ja"]), max_size=2))
            }
            if draw(st.integers(0, 5)) == 0:
                extra["reply"] = {"parent": {"uri": "at://x"}, "root": {"uri": "at://x"}}
            if draw(st.integers(0, 5)) == 0:
                extra["labels"] = {"values": [{"val": draw(st.sampled_from(["porn", "bot"]))}]}
            posts.append((did, rkey))
            events.append(post(seq, now, did, rkey, "text", **extra))
        elif action == "like" and posts:
            likes.append((did, rkey))
            events.append(reaction(seq, now, did, rkey, draw(st.sampled_from(posts))))
        elif action == "unlike" and likes:
            events.append(delete(seq, now, *likes.pop(draw(st.integers(0, len(likes) - 1))), LIKE))
        elif action == "delete" and posts:
            events.append(delete(seq, now, *draw(st.sampled_from(posts))))
        elif action == "account":
            active = draw(st.booleans())
            events.append(account(seq, now, did, None if active else "deactivated", active=active))
    return events


def ranked(events: Iterable[Event]) -> list[popular.Candidate]:
    return popular.candidates(cast(Store, MemoryStore(events)), AS_OF)


@settings(max_examples=120, deadline=None)
@given(events=days(), min_likers=st.integers(1, 3))
def test_agrees_with_a_plain_replay(events: list[Event], min_likers: int) -> None:
    replay = Replay()
    for event in events:
        replay.apply(event)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(popular, "MIN_LIKERS", min_likers)
        found = ranked(events)
    expected = replay.ranked(to_us(AS_OF), min_likers)
    assert {post.uri: post.likers for post in found} == {uri: likers for uri, (likers, _) in expected.items()}
    assert {post.uri: post.score for post in found} == pytest.approx(
        {uri: score for uri, (_, score) in expected.items()}, rel=1e-3
    )
    assert [post.score for post in found] == sorted((post.score for post in found), reverse=True)


def liked(
    author: str, at: int, likers: int, *, langs: list[str], first_seq: int, like_at: int
) -> list[Event]:
    """A post and some likes by different accounts, one microsecond apart."""
    key = tid(at)
    return [
        post(first_seq, at, author, key, "text", langs=langs),
        *(
            reaction(first_seq + 1 + n, like_at + n, f"did:fan{n}", tid(like_at + n), (author, key))
            for n in range(likers)
        ),
    ]


def test_new_likes_count_more_than_old_ones() -> None:
    old = liked("did:old", T, 20, langs=["en"], first_seq=1, like_at=T + H)
    new = liked("did:new", T + 2, 10, langs=["en"], first_seq=100, like_at=T + 23 * H)
    (first, second) = ranked([*old, *new])
    assert (first.did, first.likers, second.likers) == ("did:new", 10, 20)
    assert second.score == pytest.approx(20 * 0.5 ** (23 / 3), rel=1e-3)


def test_every_language_gets_its_own_best_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(popular, "PER_LANGUAGE", 2)
    monkeypatch.setattr(popular, "SPARE", 1)
    events, seq = [], 1
    for n in range(5):
        events += liked(f"did:en{n}", T + n, 30 + n, langs=["en-US"], first_seq=seq, like_at=T + (n + 1) * H)
        seq += 100
    events += liked("did:is", T + 6 * H, 5, langs=["is"], first_seq=seq, like_at=T + 7 * H)
    found = ranked(events)
    assert [(post.did, post.languages) for post in found] == [
        ("did:en4", ("en",)),
        ("did:en3", ("en",)),
        ("did:is", ("is",)),
    ]


def test_an_account_that_likes_a_post_many_times_counts_once() -> None:
    key = tid(T)
    fans = [reaction(2 + n, T + H + n, f"did:fan{n}", tid(T + H + n), ("did:a", key)) for n in range(5)]
    again = [
        reaction(50 + n, T + 2 * H + n, "did:fan0", tid(T + 2 * H + n), ("did:a", key)) for n in range(200)
    ]
    (found,) = ranked([post(1, T, "did:a", key, "text"), *fans, *again])
    assert found.likers == 5
    assert found.score == pytest.approx(5 * 0.5 ** (23 / 3), rel=1e-3)


def test_likes_after_the_moment_and_posts_older_than_a_day_do_not_count() -> None:
    early = liked("did:early", T, 9, langs=["en"], first_seq=1, like_at=T + H)
    events = [
        *early,
        *liked("did:late", T + 25 * H, 9, langs=["en"], first_seq=100, like_at=T + 25 * H + 100),
    ]
    store = cast(Store, MemoryStore(events))
    assert [post.did for post in popular.candidates(store, AS_OF)] == ["did:early"]
    assert [post.did for post in popular.candidates(store, AS_OF + timedelta(hours=2))] == ["did:late"]
