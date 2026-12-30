"""The ranker's answers to the feed function, also while the state changes."""

import json
import math
import random
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from threading import Thread
from typing import Any, cast

import httpx
import numpy as np
import pytest

from live_ranking.events import POST, Event, from_us, to_us
from live_ranking.feed import check as c
from live_ranking.feed.personal import RANK
from live_ranking.live import following
from live_ranking.live.following import OLDEST_US, SECOND_US, Follower
from live_ranking.live.ranker import LiveRanker
from live_ranking.live.replay import Stream, replay
from live_ranking.live.service import STATUS, RankingService
from live_ranking.live.state import State
from live_ranking.ranking import events as numbers
from live_ranking.serving.web import Request
from live_ranking.storage.store import HOUR, Store
from tests.helpers import number, tid
from tests.made_up_days import FIRST_DAY, HOUR_US, PEOPLE, made_up_days, with_reposts
from tests.memory import MemoryStore
from tests.test_cases import CASE_DAY, DAY, load
from tests.test_live_ranker import NUMBERS, SomeOrder

END = to_us(CASE_DAY + DAY)
MIDDAY = to_us(CASE_DAY) + 12 * HOUR_US
EVENTS = with_reposts(made_up_days(3, events=2000))


class Moderation:
    """Bluesky's post check. It knows all posts but some."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []
        self.gone: set[str] = set()
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        uris = request.url.params.get_list("uris")
        self.asked.append(uris)
        views = [{"uri": uri, "author": {}} for uri in uris if uri not in self.gone]
        answer = httpx.Response(
            200, json={"posts": views}, headers={"atproto-content-labelers": c.MODERATION}
        )
        return httpx.Response(502) if self.down else answer

    def check(self) -> c.PostCheck:
        return c.PostCheck(patience_s=1, attempts=1, transport=httpx.MockTransport(self))


def state_at(now_us: int) -> State:
    state = State()
    store = cast(Store, MemoryStore(EVENTS))
    Stream(state, replay(store, FIRST_DAY, CASE_DAY + DAY)).until(now_us)
    return state


@pytest.fixture(scope="module")
def midday() -> State:
    return state_at(MIDDAY)


@pytest.fixture
def bluesky() -> Moderation:
    return Moderation()


@pytest.fixture
def service(midday: State, bluesky: Moderation) -> RankingService:
    ranker = LiveRanker(midday, SomeOrder())
    now = (MIDDAY + 2 * SECOND_US) / SECOND_US
    return RankingService(ranker, "personal-1-0123abcd", bluesky.check(), now=lambda: now)


def ask(
    service: RankingService, reader: str, *seen: str, count: int = 100, popular: Sequence[str] = ()
) -> tuple[int, dict[str, Any]]:
    body = json.dumps({"reader": reader, "seen": seen, "count": count, "popular": popular}).encode()
    answer = service.handle(Request("POST", RANK, body=body))
    return answer.status, json.loads(answer.body)


def expected(state: State, reader: str, *seen: str) -> list[str]:
    """Rank in the plain way, with at most two posts of an author."""
    now_us = state.known_us
    answer = LiveRanker(state, SomeOrder()).rank(number(reader), now_us, now_us)
    authors: Counter[str] = Counter()
    found = []
    for name in state.posts.names(answer.posts):
        did, key = name.split("/")
        uri = f"at://{did}/app.bsky.feed.post/{key}"
        if uri not in seen:
            authors[did] += 1
            if authors[did] <= 2:
                found.append(uri)
    return found


def test_the_answer_is_the_list_of_the_ranker(service: RankingService, midday: State) -> None:
    several = 0
    for reader in PEOPLE:
        status, answer = ask(service, reader)
        assert status == 200
        if not LiveRanker(midday).likes(number(reader), MIDDAY):
            assert answer == {"reason": "no likes"}
            continue
        several += 1
        assert [uri for uri, _ in answer["posts"]] == expected(midday, reader)
        scores = [score for _, score in answer["posts"]]
        assert scores == sorted(scores, reverse=True)
        assert answer["as_of"] == from_us(MIDDAY).isoformat()
        assert answer["algorithm"] == "personal-1-0123abcd"
    assert several > 5


def test_the_answer_says_what_the_model_knew(
    service: RankingService, bluesky: Moderation, midday: State, reader: str
) -> None:
    every = [uri for uri, _ in ask(service, reader)[1]["posts"]]
    bluesky.gone = {every[0], every[2]}
    answer = ask(service, reader)[1]
    assert answer["likes"] == LiveRanker(midday).likes(number(reader), MIDDAY)
    names, values = answer["numbers"]["names"], answer["numbers"]["values"]
    assert set(names) == set(NUMBERS)
    known = LiveRanker(midday, SomeOrder()).rank(number(reader), MIDDAY, MIDDAY)
    uris = [f"at://{name.replace('/', '/app.bsky.feed.post/')}" for name in midday.posts.names(known.posts)]
    assert len(values) == len(answer["posts"]) > 3
    for (uri, _), row in zip(answer["posts"], values, strict=True):
        knew = known.known.slice(uris.index(uri), 1).to_pylist()[0]
        for name, value in zip(names, row, strict=True):
            assert (value is None) == math.isnan(knew[name])
            assert value is None or value == pytest.approx(knew[name], rel=1e-6)
    found_by = [names.index(f"{method}_place") for method in ("popular", "shared", "authors")]
    assert all(any(row[place] is not None for place in found_by) for row in values), "something brought each"


def test_popular_posts_have_to_fit_the_reader_too(
    service: RankingService, midday: State, reader: str
) -> None:
    """Not those that are liked already, their own, gone, seen, or unknown."""
    con, now = load(EVENTS), MIDDAY
    recent = f"since_us >= {now} - 86400000000 AND since_us < {now} AND NOT reply AND NOT unsafe"
    offered = con.execute(f"SELECT post, author, until_us < {now} FROM posts WHERE {recent}").fetchall()
    liked = con.execute(
        f"""SELECT post FROM likes WHERE reader = {number(reader)} AND since_us < {now} AND until_us >= {now}
        AND since_us >= {now} - 86400000000"""
    ).fetchall()
    names = {
        number(f"{e.did}/{e.rkey}"): f"at://{e.did}/{e.collection}/{e.rkey}"
        for e in EVENTS
        if e.collection == POST
    }
    every, fitting = [], []
    for post, author, gone in offered:
        every.append(names[post])
        if not gone and author != number(reader) and (post,) not in liked:
            fitting.append(names[post])
    assert 3 < len(fitting) < len(every)
    unknown = "at://did:other/app.bsky.feed.post/3"
    assert ask(service, reader, popular=[*every, unknown])[1]["popular"] == fitting
    assert ask(service, reader, fitting[1], popular=every)[1]["popular"] == [fitting[0], *fitting[2:]]


@pytest.fixture
def reader(midday: State) -> str:
    """The reader with the most posts to show."""
    known = [each for each in PEOPLE if LiveRanker(midday).likes(number(each), MIDDAY)]
    return max(known, key=lambda each: len(expected(midday, each)))


def test_posts_that_were_seen_make_room_for_others(
    service: RankingService, midday: State, reader: str
) -> None:
    before = [uri for uri, _ in ask(service, reader)[1]["posts"]]
    seen = before[0], before[2], "at://did:other/app.bsky.feed.post/3", "nonsense"
    after = [uri for uri, _ in ask(service, reader, *seen)[1]["posts"]]
    assert after == expected(midday, reader, *seen)
    assert not {*seen} & {*after}
    assert before[1] in after


def test_only_posts_that_bluesky_passes_are_shown(
    service: RankingService, bluesky: Moderation, reader: str
) -> None:
    before = [uri for uri, _ in ask(service, reader)[1]["posts"]]
    bluesky.gone = {before[0], before[3]}
    assert [uri for uri, _ in ask(service, reader)[1]["posts"]] == [
        uri for uri in before if uri not in bluesky.gone
    ]
    bluesky.down = True
    assert ask(service, reader) == (503, {"reason": "not checked"})


def test_a_look_for_new_posts_asks_bluesky_once(
    service: RankingService, bluesky: Moderation, midday: State, reader: str
) -> None:
    first, second = expected(midday, reader)[:2]
    assert [uri for uri, _ in ask(service, reader, count=1)[1]["posts"]] == [first]
    assert [len(asked) <= c.BATCH for asked in bluesky.asked] == [True]
    bluesky.gone = {first}
    assert [uri for uri, _ in ask(service, reader, count=1)[1]["posts"]] == [second]


def test_a_state_that_is_behind_is_not_asked(midday: State, bluesky: Moderation, reader: str) -> None:
    for late_us, status in ((OLDEST_US, 200), (OLDEST_US + SECOND_US, 503)):
        now = (MIDDAY + late_us) / SECOND_US
        service = RankingService(LiveRanker(midday, SomeOrder()), "x", bluesky.check(), now=lambda: now)  # noqa: B023
        found = ask(service, reader)
        assert found[0] == status
    assert found[1] == {"reason": "behind"}


def test_an_account_without_likes_gets_a_reason(service: RankingService, bluesky: Moderation) -> None:
    assert ask(service, "did:plc:never-here") == (200, {"reason": "no likes"})
    assert bluesky.asked == []


@pytest.mark.parametrize(
    "body",
    [b"", b"[]", b"{}", b'{"reader": 1, "seen": [], "count": 1}', b'{"reader": "a", "seen": 5, "count": 1}',
     b'{"reader": "a", "seen": [1], "count": 1}', b'{"reader": "a", "seen": [], "count": "many"}',
     b'{"reader": "a", "seen": [], "count": 1, "popular": 3}'],
)  # fmt: skip
def test_questions_that_make_no_sense_are_refused(service: RankingService, body: bytes) -> None:
    assert service.handle(Request("POST", RANK, body=body)).status == 400


def test_it_says_how_it_is(service: RankingService, midday: State) -> None:
    answer = json.loads(service.handle(Request("GET", STATUS)).body)
    assert answer["as_of"] == from_us(MIDDAY).isoformat()
    assert answer["seconds_behind"] == 2
    assert answer["in_memory"]["hours"] == len({part.begin_us for part in midday.likes.parts}) > 20
    assert answer["in_memory"]["likes"] == sum(map(len, midday.likes.parts)) > 100
    assert answer["largest_memory_bytes"] > 1e7
    for method, path in (("GET", RANK), ("POST", STATUS), ("GET", "/")):
        assert service.handle(Request(method, path)).status == 404


def test_nobody_reads_the_state_while_it_changes(service: RankingService, reader: str) -> None:
    """Collisions are too rare to provoke. So both sides are made to wait for the other one."""
    state = state_at(MIDDAY)
    news = next(replay(cast(Store, MemoryStore(EVENTS)), CASE_DAY + 13 * HOUR, CASE_DAY + 14 * HOUR))
    for lock, work in (
        (service._state.lock, lambda: ask(service, reader)),
        (service._state.lock, lambda: service.handle(Request("GET", STATUS))),
        (state.lock, lambda: state.take(news)),
    ):
        thread = Thread(target=work)
        with lock:
            thread.start()
            thread.join(0.3)
            assert thread.is_alive()
            assert state.known_us == MIDDAY
        thread.join(10)
        assert not thread.is_alive()
    assert state.known_us == MIDDAY + 2 * HOUR_US


def test_answers_fit_their_moment_while_news_come_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bluesky: Moderation
) -> None:
    """Every answer has to be the one that a state gives which stands still at the same moment."""
    monkeypatch.setattr(following, "SHORTEST_US", 600 * SECOND_US)
    state = state_at(MIDDAY)

    class Source:
        name, host = "made up", "test"

        def events(self, start_us: int, end_us: int) -> Iterator[Event]:
            yield from (event for event in EVENTS if event.seen_us >= start_us)
            follower.stop()
            yield Event(10**6, END, "did:last", "account")

    def now() -> float:
        return state.known_us / SECOND_US

    follower = Follower(state, Source(), tmp_path, now=now)
    service = RankingService(LiveRanker(state, SomeOrder()), "x", bluesky.check(), now=now)
    thread = Thread(target=follower.run)
    thread.start()
    draw, answers = random.Random(1), list[tuple[int, str, list[str]]]()
    try:
        while thread.is_alive():
            reader = draw.choice(PEOPLE)
            found = ask(service, reader)[1]
            if "posts" in found:
                as_of_us = to_us(datetime.fromisoformat(found["as_of"]))
                answers.append((as_of_us, reader, [uri for uri, _ in found["posts"]]))
            time.sleep(0.002)
    finally:
        follower.stop()
        thread.join()
    assert len({as_of_us for as_of_us, *_ in answers}) > 10
    again = State()
    stream = Stream(again, replay(cast(Store, MemoryStore(EVENTS)), FIRST_DAY, CASE_DAY + DAY))
    for as_of_us, reader, then in sorted(answers):
        stream.until(as_of_us)
        assert then == expected(again, reader)


def test_names_have_the_same_numbers_as_in_the_database() -> None:
    names = ["did:plc:abc", f"did:web:a.test/{tid(END)}", "", "did:ü/ö", *(f"did:{n}" for n in range(20))]
    assert [numbers.number(name) for name in names] == [number(name) for name in names]
    assert np.array([numbers.number(name) for name in names], np.uint64).max() > 2**63
