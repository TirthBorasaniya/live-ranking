"""The page with the list for one account: what it shows, and that nothing stays behind."""

import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from live_ranking.events import Event, to_us
from live_ranking.live import showing
from live_ranking.live.following import SECOND_US, Follower
from live_ranking.live.ranker import LiveRanker
from live_ranking.live.replay import Stream, replay
from live_ranking.live.service import RankingService
from live_ranking.live.showing import HOURS, NotShown, Viewer, account, show
from live_ranking.live.state import State
from live_ranking.ranking import cli
from live_ranking.serving.web import Request
from live_ranking.sources.live import LiveSource
from live_ranking.storage.store import Store
from tests.helpers import number, post, reaction, tid
from tests.made_up_days import FIRST_DAY, HOUR_US, PEOPLE
from tests.memory import MemoryStore
from tests.test_cases import CASE_DAY, DAY
from tests.test_end_to_end import with_a_small_model
from tests.test_live_ranker import SomeOrder
from tests.test_ranking_service import EVENTS, MIDDAY, Moderation, expected, state_at

LINK = re.compile(r'src="https://embed\.bsky\.app/embed/([^?"]+)\?id=(\w+)&amp;colorMode=system"')


@pytest.fixture(scope="module")
def midday() -> State:
    return state_at(MIDDAY)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return with_a_small_model(tmp_path)


@pytest.fixture
def bluesky() -> Moderation:
    return Moderation()


def viewer(state: State, bluesky: Moderation, reader: str, *, side: float = 0.9, **more: Any) -> Viewer:
    def now() -> float:
        return state.known_us / SECOND_US + 3

    follower = Follower(state, cast(LiveSource, None), None, now=now)
    follower.ready.set()
    service = RankingService(LiveRanker(state, SomeOrder()), "x", bluesky.check(), now=now)
    draw = cast(Any, type("Coin", (), {"random": lambda _: side})())
    return Viewer(service, follower, "me.test", reader, ("en",), MIDDAY - 10 * HOUR_US, draw=draw, **more)


def ask(page: Viewer, path: str = "/") -> str:
    answer = page.handle(Request("GET", path))
    assert (answer.status, answer.headers["cache-control"]) == (200, "no-store")
    return answer.body.decode()


@pytest.fixture
def reader(midday: State) -> str:
    known = [each for each in PEOPLE if LiveRanker(midday).likes(number(each), MIDDAY)]
    return max(known, key=lambda each: len(expected(midday, each)))


def test_the_page_has_both_lists(midday: State, bluesky: Moderation, reader: str) -> None:
    text = ask(viewer(midday, bluesky, reader))
    found = {side: [uri for uri, name in LINK.findall(text) if name[0] == side] for side in "ab"}
    own = [uri.removeprefix("at://") for uri in expected(midday, reader)][: showing.POSTS]
    assert found["a"] == own
    assert 0 < len(found["b"]) <= showing.POSTS
    assert 'List A<span class="secret">: the list that is made for you' in text
    assert text.count("place ") >= len(own), "it says what found each post"
    likes = LiveRanker(midday).likes(number(reader), MIDDAY)
    assert f"({likes} posts)" in text
    assert "3 seconds old" in text


def test_the_lists_have_no_fixed_sides(midday: State, bluesky: Moderation, reader: str) -> None:
    one, other = (ask(viewer(midday, bluesky, reader, side=side)) for side in (0.9, 0.1))
    assert 'List A<span class="secret">: the list that is made for you' in one
    assert 'List B<span class="secret">: the list that is made for you' in other
    assert "made for you" not in one.split("<main>")[0], "nothing gives it away before"


def test_popular_posts_are_in_the_wanted_languages_and_fit(midday: State, reader: str) -> None:
    ranker = LiveRanker(midday)
    found = ranker.popular(number(reader), ("de",), MIDDAY)
    assert len(found) > 0
    about = midday.posts.about(found)
    assert all("de" in midday.languages.known[each].split(",") for each in about.languages.tolist())
    assert ranker.fits(number(reader), found, MIDDAY).all()


def test_somebody_without_likes_is_told_what_to_do(midday: State, bluesky: Moderation) -> None:
    text = ask(viewer(midday, bluesky, "did:plc:never-here"))
    assert "no like of yours" in text
    assert len(LINK.findall(text)) > 0
    assert "List A" not in text


def test_while_bluesky_is_late_the_page_says_so(midday: State, bluesky: Moderation, reader: str) -> None:
    bluesky.down = True
    text = ask(viewer(midday, bluesky, reader))
    assert "Reload the page" in text
    assert LINK.findall(text) == []


def test_the_page_says_how_far_the_day_is_read(midday: State, bluesky: Moderation, reader: str) -> None:
    clock = [0.0]
    page = viewer(midday, bluesky, reader, clock=lambda: clock[0])
    page._begin_us, page.follower._now = MIDDAY - HOUR_US, lambda: (MIDDAY + 3 * HOUR_US) / SECOND_US
    clock[0] = 120.0
    text = ask(page)
    assert "25% of the last day is read, about 6 more minutes" in text
    assert 'http-equiv="refresh"' in text
    page.follower._now = lambda: MIDDAY / SECOND_US + 5
    assert "List A" in ask(page)
    page.follower._now = lambda: MIDDAY / SECOND_US + 500
    assert "List A" in ask(page), "it has been read"


def test_nothing_else_is_answered(midday: State, bluesky: Moderation, reader: str) -> None:
    page = viewer(midday, bluesky, reader)
    assert [page.handle(Request(*each)).status for each in (("POST", "/"), ("GET", "/rank"))] == [404, 404]


def test_an_account_is_found_by_its_handle() -> None:
    def bluesky(request: httpx.Request) -> httpx.Response:
        known = request.url.params["handle"] == "me.bsky.social"
        return httpx.Response(200, json={"did": "did:plc:me"}) if known else httpx.Response(400)

    transport = httpx.MockTransport(bluesky)
    assert account("@me.bsky.social", transport=transport) == "did:plc:me"
    assert account("did:plc:me") == "did:plc:me"
    with pytest.raises(NotShown, match="does not know"):
        account("you.bsky.social", transport=transport)
    for nonsense in ("me", "me bsky.social", "../secret"):
        with pytest.raises(NotShown, match="give a handle"):
            account(nonsense, transport=transport)


class Day:
    """A day in which everybody likes everything. It ends when it is read, and then only time goes by."""

    name, host = "made up", "test"
    bytes_read = 0

    def __init__(self) -> None:
        self.began: list[int] = []

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        self.began.append(start_us)
        seq = 0
        for at in range(start_us + SECOND_US, time.time_ns() // 1000, 1800 * SECOND_US):
            seq += 10
            yield post(seq, at, "did:plc:author", tid(at), "text", langs=["en"])
            for who in range(7):
                when = at + (1 + who) * SECOND_US
                yield reaction(seq + 1 + who, when, f"did:plc:{who}", tid(when), ("did:plc:author", tid(at)))
        while True:
            seq += 10
            yield Event(seq, time.time_ns() // 1000, "did:tick", "account")
            time.sleep(0.02)


def test_it_reads_less_than_a_day_and_leaves_no_file(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    states: list[State] = []

    class Noted(State):
        def __init__(self, **more: Any) -> None:
            super().__init__(**more)
            states.append(self)

    monkeypatch.setattr(showing, "State", Noted)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temporary"))
    (tmp_path / "temporary").mkdir()
    before = sorted(tmp_path.rglob("*"))
    source = Day()
    show(folder, "did:plc:3", source=cast(LiveSource, source), check=Moderation().check(), open_h=1 / 3600)
    assert sorted(tmp_path.rglob("*")) == before
    now_us = time.time_ns() // 1000
    assert 21 * HOUR_US < now_us - source.began[0] < 24 * HOUR_US
    (state,) = states
    assert now_us - min(part.begin_us for part in state.likes.parts) < 24 * HOUR_US
    assert len(state.posts.parts) > 20
    assert "ready" in capsys.readouterr().err


def test_nothing_in_memory_is_older_than_a_day() -> None:
    state = State(hours=HOURS)
    stream = Stream(state, replay(cast(Store, MemoryStore(EVENTS)), FIRST_DAY, CASE_DAY + DAY))
    for minutes in range(26 * 60, 48 * 60, 7 * 60 + 13):
        now_us = to_us(FIRST_DAY) + minutes * 60 * SECOND_US
        stream.until(now_us)
        kept = [part for each in (state.likes, state.reposts, state.posts) for part in cast(Any, each).parts]
        assert 22 * HOUR_US < now_us - min(part.begin_us for part in kept) < 24 * HOUR_US


def test_far_too_much_data_ends_it(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(showing, "MOST_BYTES", 10)
    source = Day()
    source.bytes_read = 11
    monkeypatch.setattr(source, "events", lambda *_: iter(()))
    with pytest.raises(NotShown, match="more than"):
        show(folder, "did:plc:3", source=cast(LiveSource, source), check=Moderation().check())


def test_the_command_explains_what_is_missing(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--data-dir", str(tmp_path), "show", "me.bsky.social"]) == 1
    assert "no model has learned" in capfd.readouterr().err
