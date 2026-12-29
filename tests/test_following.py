"""The live state behind the live stream. It must hold what the SQL has for the same events."""

import random
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from websockets.exceptions import ConnectionClosedError

from live_ranking.events import Event, HourUnavailable, SourceError, to_us
from live_ranking.live import copies, following, parts
from live_ranking.live.following import SECOND_US, Follower, begin
from live_ranking.live.hourly import Hourly
from live_ranking.live.ranker import LiveRanker
from live_ranking.live.state import State
from tests.helpers import START, account, number, post, reaction, tid
from tests.made_up_days import FIRST_DAY, HOUR_US, made_up_days, with_reposts
from tests.test_cases import CASE_DAY, DAY, load
from tests.test_live import TYPE, Server, commit
from tests.test_live_state import reactions, written

T = to_us(START)
END = to_us(CASE_DAY + DAY)
MINUTE = 60 * SECOND_US


def payload(event: Event) -> dict[str, Any]:
    """Return an event as the live stream sends it."""
    sent = commit(event.seq, event.seen_us, did=event.did)
    if event.kind == "account":
        of_account = {"active": event.active, "status": event.status}
        return {**sent, "$type": TYPE + "account", "account": of_account}
    content = {"collection": event.collection, "rkey": event.rkey, "record": event.record}
    return {**sent, "operation": event.kind, **content}


class Network:
    """Sends events, and says what time it is: some time after the last event that was sent."""

    name, host = "test", "live.test"

    def __init__(self, source: Any, behind_us: Callable[[], int] = lambda: 0) -> None:
        self.source, self.behind_us, self.now_us = source, behind_us, T
        self.follower: Follower | None = None
        self.began: list[int] = []

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        self.began.append(start_us)
        for event in self.source.events(start_us, end_us):
            self.now_us = event.seen_us + self.behind_us()
            yield event

    def follow(self, state: State, copy: Path, *, until_us: int = END) -> Follower:
        """Follow the stream to a moment. An event that comes later has to be there."""
        clock = [0.0]

        def now() -> float:
            clock[0] += 1
            return self.now_us / SECOND_US

        self.follower = Follower(state, self, copy, now=now, clock=lambda: clock[0])
        take = state.take

        def taken(news: Any) -> None:
            take(news)
            if state.known_us >= until_us:
                follower.stop()

        follower = self.follower
        state.take = taken  # type: ignore[method-assign]
        follower.run()
        return follower


class Events:
    """A source without a network. ``script`` may change what it sends each time."""

    def __init__(self, events: list[Event], *script: Exception | None) -> None:
        self.all, self.script = events, list(script)

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        if self.script and (error := self.script.pop(0)):
            raise error
        return (event for event in self.all if start_us <= event.seen_us < end_us)


def last(at_us: int) -> Event:
    return account(10**6, at_us, "did:last", None, active=True)


@pytest.fixture(autouse=True)
def without_breaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(following, "BREAK_S", 0.0)


@pytest.mark.parametrize("seed", range(4))
def test_the_state_holds_the_rows_of_the_sql(
    seed: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection drops again and again, at first for longer. The pieces have any length."""
    monkeypatch.setattr(parts, "SMALL", 30)
    monkeypatch.setattr(following, "SHORTEST_US", 23 * MINUTE)
    monkeypatch.setattr(following, "LONGEST_US", 3 * HOUR_US)
    events, draw = with_reposts(made_up_days(seed, events=1200)), random.Random(seed)
    server = Server([payload(event) for event in [*events, last(END + HOUR_US)]])
    lost = ConnectionClosedError(None, None)

    def refuses(_: list[bytes]) -> list[bytes | Exception]:
        return [lost]

    def drops(frames: list[bytes]) -> list[bytes | Exception]:
        return [*frames[: draw.choice([0, 40, 400])], lost]

    server.script = [refuses] * 6 + [drops] * 20
    network = Network(server.source(), lambda: draw.choice([0, 2 * HOUR_US, 20 * HOUR_US]))
    state = State(hours=100, known_us=to_us(FIRST_DAY))
    # Nothing of these days is too old.
    monkeypatch.setattr(following, "HOURS", 100)
    network.follow(state, tmp_path)
    assert network.began[:2] == [to_us(FIRST_DAY)] * 2, "six failures in a row end the first attempt"
    assert len(server.cursors) > 7
    con = load(events)
    for table in ("likes", "reposts"):
        rows = f"SELECT reader, post, author, since_us, until_us FROM {table}"
        assert reactions(state, table) == sorted(con.execute(rows).fetchall()), table
        assert len(reactions(state, table)) > 150
    rows = "SELECT post, author, languages, reply OR unsafe, since_us, until_us FROM posts"
    expected = [(p, a, set(languages), *rest) for p, a, languages, *rest in con.execute(rows).fetchall()]
    assert written(state) == sorted(expected, key=lambda row: row[0])


def test_pieces_are_short_when_the_state_is_up_to_date(tmp_path: Path) -> None:
    follower = Follower(State(known_us=T), Network(Events([])), tmp_path, now=lambda: now_us / SECOND_US)
    now_us = T + SECOND_US
    piece = follower._piece()
    assert (piece.begin_us, piece.before_us) == (T, T + SECOND_US)
    now_us = T + 20 * MINUTE
    assert follower._piece().before_us == T + 2 * MINUTE
    now_us = T + 20 * HOUR_US
    assert follower._piece().before_us == T + 5 * MINUTE
    follower.state.known_us = T + HOUR_US - SECOND_US
    assert follower._piece().before_us == T + HOUR_US, "a piece ends with its hour"
    follower.state.known_us = T + HOUR_US + 5 * MINUTE
    now_us = T
    assert follower._piece().before_us == T + HOUR_US + 5 * MINUTE + SECOND_US, "clocks may disagree"


def day() -> list[Event]:
    """Half a day in which somebody writes a post every ten minutes, and everybody likes it."""
    found: list[Event] = []
    for at in range(T, T + 12 * HOUR_US, 10 * MINUTE):
        found.append(post(len(found) + 1, at, "did:author", tid(at), "text", langs=["en"]))
        for who in range(8):
            when = at + (1 + who) * MINUTE
            found.append(reaction(len(found) + 1, when, f"did:{who}", tid(when), ("did:author", tid(at))))
    return [*found, last(T + 13 * HOUR_US)]


def test_it_is_ready_when_a_request_has_nothing_to_wait_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared: list[tuple[int, int]] = []
    of = Hourly.of

    def noted(*args: Any) -> Hourly:
        prepared.append((args[3], state.known_us))
        return of(*args)

    monkeypatch.setattr(Hourly, "of", noted)
    state, network = State(known_us=T), Network(Events(day()), lambda: 2 * HOUR_US)
    network.follow(state, tmp_path / "behind", until_us=T + 5 * HOUR_US)
    assert network.follower
    assert not network.follower.ready.is_set()
    assert prepared == [], "nobody asks a state that is behind"

    network.behind_us = lambda: 5 * MINUTE
    follower = network.follow(state, tmp_path / "ready", until_us=T + 7 * HOUR_US + 5 * MINUTE)
    assert follower.ready.is_set()
    assert [hour for hour, _ in prepared] == [T + hour * HOUR_US for hour in (4, 5, 6, 7)]
    assert all(known - hour < 6 * MINUTE for hour, known in prepared[1:]), "ten minutes ahead of its use"
    before = len(prepared)
    posts, _ = LiveRanker(state).find(number("did:0"), state.known_us, state.known_us)
    assert len(posts) == 0, "this reader liked all posts"
    assert len(prepared) == before


def test_a_copy_is_made_now_and_then_and_at_the_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[int] = []
    monkeypatch.setattr(copies, "save", lambda state, _: saved.append(state.known_us))
    monkeypatch.setattr(following, "COPY_EVERY_S", 30)
    network = Network(Events(day()), lambda: 50 * MINUTE)
    network.follow(State(known_us=T), tmp_path, until_us=T + 5 * HOUR_US)
    assert len(saved) > 2
    assert saved[-1] == T + 5 * HOUR_US


def test_a_copy_that_fails_does_not_stop_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*_: object) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(copies, "save", full)
    monkeypatch.setattr(following, "COPY_EVERY_S", 1)
    state = State(known_us=T)
    Network(Events(day()), lambda: 50 * MINUTE).follow(state, tmp_path, until_us=T + 5 * HOUR_US)
    assert state.known_us == T + 5 * HOUR_US
    assert "the copy failed" in caplog.text


def test_it_goes_on_from_a_copy_that_is_recent_enough(tmp_path: Path) -> None:
    state = begin(tmp_path, T, HOUR_US)
    assert (state.known_us, len(state.likes.parts)) == (T - HOUR_US, 0), "there is no copy"
    network = Network(Events(day()), lambda: 50 * MINUTE)
    network.follow(state, tmp_path, until_us=T + 5 * HOUR_US)
    again = begin(tmp_path, T + 29 * HOUR_US, HOUR_US)
    assert again.known_us == T + 5 * HOUR_US
    assert reactions(again, "likes") == reactions(state, "likes") != []
    late = begin(tmp_path, T + 31 * HOUR_US, HOUR_US)
    assert (late.known_us, len(late.likes.parts)) == (T + 30 * HOUR_US, 0), "all of it is too old"


def test_a_copy_that_cannot_be_read_is_not_used(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    network = Network(Events(day()), lambda: 50 * MINUTE)
    network.follow(State(known_us=T), tmp_path, until_us=T + HOUR_US)
    next(tmp_path.glob("likes-*.npz")).write_bytes(b"half of a file")
    assert begin(tmp_path, T + 2 * HOUR_US, HOUR_US).known_us == T + HOUR_US
    assert "cannot be read" in caplog.text


def test_after_a_very_long_break_it_goes_on_with_the_last_day(tmp_path: Path) -> None:
    events = [*day()[:-1], last(T + 60 * HOUR_US)]
    state, network = State(known_us=T), Network(Events(events), lambda: 50 * MINUTE)
    network.follow(state, tmp_path, until_us=T + 2 * HOUR_US)
    network.now_us = T + 70 * HOUR_US
    network.source = Events([last(T + 71 * HOUR_US)])
    network.follow(state, tmp_path, until_us=T + 70 * HOUR_US)
    assert network.began[-1] == T + 45 * HOUR_US
    assert (len(state.likes.parts), len(state.posts.parts)) == (0, 0)


def test_a_failure_of_any_kind_does_not_end_it(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    failures = SourceError("down"), HourUnavailable("too old"), RuntimeError("a fault in the code")
    network = Network(Events(day(), *failures), lambda: 50 * MINUTE)
    state = State(known_us=T)
    network.follow(state, tmp_path, until_us=T + HOUR_US)
    assert network.began[:4] == [T] * 4
    assert state.known_us == T + HOUR_US
    assert len(np.concatenate([part.since for part in state.likes.parts])) == 6 * 8
    assert caplog.text.count("the stream failed") == 2
    assert caplog.text.count("could not be taken in") == 1
