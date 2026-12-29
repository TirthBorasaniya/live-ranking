"""The feed with a list for each reader, from the request to the log, with a stand-in for the ranker."""

import json
import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from live_ranking.feed import personal as p
from live_ranking.feed import service as s
from live_ranking.feed.history import History
from live_ranking.feed.limits import within
from live_ranking.feed.lists import Entry, Lists, compose, publish
from live_ranking.feed.personal import Personal, Ranker
from live_ranking.objects import Folder
from live_ranking.serving.web import Request
from tests.helpers import START
from tests.lexicon import check_output
from tests.tokens import FakeDirectory, Reader

GENERATOR = f"at://did:plc:{'o' * 24}/app.bsky.feed.generator"
POPULAR, OWN = f"{GENERATOR}/popular-now", f"{GENERATOR}/personal-now"
NOW = START.timestamp()
SEEN = "app.bsky.feed.defs#interactionSeen"


def uri(kind: str, n: int) -> str:
    return f"at://did:plc:{kind * 24}/app.bsky.feed.post/{n:03}"


class Rankers:
    """Stands in for the ranker. It has 60 posts for every reader, and says so in the form of the real one."""

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.posts = [uri("q", n) for n in range(60)]
        self.liked: set[str] = set()
        self.instead: Callable[[], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", p.RANK)
        asked = json.loads(request.content)
        self.asked.append(asked)
        if self.instead:
            return self.instead()
        posts = [[post, 1.5] for post in self.posts if post not in asked["seen"]][: asked["count"]]
        answer = {
            "as_of": START.isoformat(),
            "algorithm": "personal-1-0123abcd",
            "posts": posts,
            "numbers": {"names": ["age"], "values": [[number / 4] for number in range(len(posts))]},
            "popular": [post for post in asked["popular"] if post not in {*asked["seen"], *self.liked}],
        }
        return httpx.Response(200, json=answer)


class Coin(random.Random):
    """Always falls on the same side."""

    def __init__(self, side: float) -> None:
        super().__init__(1)
        self.side = side

    def random(self) -> float:
        return self.side


NEVER_MIXED, ALWAYS_MIXED = Coin(0.99), Coin(0.0)
NOTHING = {"as_of": START.isoformat(), "algorithm": "x", "posts": [], "numbers": {}, "popular": []}


class Feeds:
    """The feed function with both feeds. There are 100 popular posts, half of them Japanese."""

    def __init__(self, folder: Path, draw: random.Random = NEVER_MIXED) -> None:
        self.files, self.ranker = Folder(folder), Rankers()
        self.reader, self.other = Reader("r"), Reader("t")
        self.accounts = FakeDirectory(self.reader, self.other)
        self.now = NOW
        history = History(self.files, b"k" * 32)
        ranker = Ranker("http://ranker.test", transport=httpx.MockTransport(self.ranker))
        self.service = s.FeedService(
            hostname="feed.test",
            feed_uri=POPULAR,
            contact="operator.test",
            lists=Lists(self.files, clock=lambda: self.now),
            history=history,
            directory=self.accounts.directory(),
            personal=Personal(OWN, ranker, history, draw=draw),
            now=lambda: self.now,
        )

    def publish(self) -> None:
        entries = [Entry(uri("p", n), 200.0 - n, ("en",) if n % 2 else ("ja",)) for n in range(100)]
        publish(self.files, compose(START, "popular-1", entries, per_author=1000))

    def ask(
        self,
        *,
        by: Reader | None = None,
        signed: bool = True,
        feed: str = OWN,
        languages: str = "",
        **query: str,
    ) -> dict[str, Any]:
        self.now += 1
        token = (by or self.reader).token(self.service.did, s.SKELETON, self.now + 60)
        headers = {"accept-language": languages, **({"authorization": f"Bearer {token}"} if signed else {})}
        answer = self.service.handle(Request("GET", f"/xrpc/{s.SKELETON}", {"feed": feed, **query}, headers))
        found: dict[str, Any] = json.loads(answer.body)
        assert answer.status == 200, found
        check_output(s.SKELETON, found)
        return found

    def report(self, page: dict[str, Any], *posts: str, by: Reader | None = None, event: str = SEEN) -> None:
        """Say that some posts of a page were seen or liked, as Bluesky's app does."""
        token = (by or self.reader).token(self.service.did, s.INTERACTIONS, self.now + 60)
        body = {"interactions": [{"item": post, "event": event, "reqId": page["reqId"]} for post in posts]}
        headers = {"authorization": f"Bearer {token}"}
        request = Request("POST", f"/xrpc/{s.INTERACTIONS}", {}, headers, json.dumps(body).encode())
        assert self.service.handle(request).status == 200

    def log(self, kind: str = "shown") -> list[dict[str, Any]]:
        keys = [item.key for item in self.files.items("readers/") if item.key.endswith(f"-{kind}.json")]
        found = [json.loads(self.files.read(key) or b"") for key in keys]
        return sorted(found, key=lambda each: str(each["at"]))


@pytest.fixture
def feeds(tmp_path: Path) -> Feeds:
    made = Feeds(tmp_path)
    made.publish()
    return made


def posts(page: dict[str, Any]) -> list[str]:
    return [post["post"] for post in page["feed"]]


def test_a_visit_stays_with_the_list_that_it_began_with(feeds: Feeds) -> None:
    first = feeds.ask(limit="25")
    assert posts(first) == [uri("q", n) for n in range(25)]
    feeds.ranker.posts = [uri("z", n) for n in range(60)]
    feeds.now += 60
    second = feeds.ask(limit="25", cursor=first["cursor"])
    assert posts(second) == [uri("q", n) for n in range(25, 50)]
    assert len(feeds.ranker.asked) == 1
    asked = feeds.ranker.asked[0]
    popular = [uri("p", n) for n in range(100)]
    assert asked == {"reader": feeds.reader.did, "seen": [], "popular": popular, "count": 100}
    assert posts(feeds.ask(limit="5")) == [uri("z", n) for n in range(5)], "a new visit has a new list"

    pages = feeds.log()
    assert [(page["feed"], page["reason"], page["algorithm"]) for page in pages] == [
        ("personal-now", None, "personal-1-0123abcd")
    ] * 3
    assert pages[0]["posts"] == [[n, uri("q", n)] for n in range(25)]
    assert pages[1]["posts"] == [[n, uri("q", n)] for n in range(25, 50)]
    kept = feeds.log("list")
    assert [each["list"] for each in kept] == [pages[0]["list"], pages[2]["list"]]
    assert kept[0]["list"] == pages[1]["list"]
    assert kept[0]["as_of"] == START.isoformat()


def test_both_lists_are_written_down_even_if_only_one_is_shown(feeds: Feeds) -> None:
    feeds.ranker.liked = {uri("p", 1)}
    assert posts(feeds.ask(limit="30", languages="en")) == [uri("q", n) for n in range(30)]
    (visit,) = feeds.log("list")
    assert not visit["mixed"]
    assert visit["own"] == [[uri("q", n), 1.5] for n in range(60)]
    assert visit["numbers"] == {"names": ["age"], "values": [[n / 4] for n in range(60)]}
    assert visit["popular"] == [uri("p", n) for n in range(3, 100, 2)], "those that fit, in the language"
    assert visit["popular_list"] == feeds.service.lists.current().version
    assert visit["turns"] == [["personal", n] for n in range(60)]


def test_in_a_mixed_visit_both_lists_take_turns(tmp_path: Path) -> None:
    feeds = Feeds(tmp_path, ALWAYS_MIXED)
    feeds.publish()
    feeds.ranker.posts = [uri("q", 0), uri("p", 3), *(uri("q", n) for n in range(1, 60))]
    first = feeds.ask(limit="6", languages="en")
    # The third post is on both lists. The reader's own one brings it, so the other goes on with its next one.
    expected = [uri(*post) for post in (("q", 0), ("p", 1), ("p", 3), ("p", 5), ("q", 1), ("p", 7))]
    assert posts(first) == expected
    (visit,) = feeds.log("list")
    assert visit["mixed"]
    assert visit["turns"][:6] == [
        ["personal", 0], ["popular", 0], ["personal", 1], ["popular", 2], ["personal", 2], ["popular", 3],
    ]  # fmt: skip
    assert feeds.log()[0]["algorithm"] == "personal-1-0123abcd+popular-1"
    second = feeds.ask(limit="100", languages="en", cursor=first["cursor"])
    assert len({*posts(first), *posts(second)}) == len(visit["turns"]) == 2 * 49
    third = feeds.ask(limit="5", languages="en", cursor=second["cursor"])
    assert posts(third) == [uri("p", n) for n in range(1, 11, 2)], "then the popular list begins"


def test_popular_posts_follow_the_list_of_the_reader(feeds: Feeds) -> None:
    pages, query = [feeds.ask(limit="50", languages="en")], {}
    while "cursor" in pages[-1]:
        query = {"cursor": pages[-1]["cursor"]}
        pages.append(feeds.ask(limit="50", languages="en", **query))
    shown = [posts(page) for page in pages]
    assert [len(each) for each in shown] == [50, 10, 50]
    assert shown[0] + shown[1] == [uri("q", n) for n in range(60)]
    assert shown[2] == [uri("p", n) for n in range(1, 100, 2)]
    assert [page["reason"] for page in feeds.log()] == [None, None, "reads on"]


def slow() -> httpx.Response:
    time.sleep(1.5)
    return httpx.Response(200, json={"reason": "too late to matter"})


def refused() -> httpx.Response:
    raise httpx.ConnectError("nobody listens")


@pytest.mark.parametrize(
    ("instead", "reason"),
    [
        (lambda: httpx.Response(200, json={"reason": "no likes"}), "no likes"),
        (lambda: httpx.Response(503, json={"reason": "behind"}), "behind"),
        (refused, "no answer"),
        (slow, "no answer"),
        (lambda: httpx.Response(500), "no answer"),
        (lambda: httpx.Response(200, text="<html>"), "no answer"),
        (lambda: httpx.Response(200, json=[]), "no answer"),
        (lambda: httpx.Response(200, json={"as_of": "now", "algorithm": "x", "posts": []}), "no answer"),
        (lambda: httpx.Response(200, json=NOTHING), "nothing new"),
    ],
)  # fmt: skip
def test_readers_get_popular_posts_whatever_happens_to_the_ranker(
    feeds: Feeds, monkeypatch: pytest.MonkeyPatch, instead: Callable[[], httpx.Response], reason: str
) -> None:
    monkeypatch.setattr(p, "RANKER_S", 0.2)
    feeds.ranker.instead = instead
    began = time.monotonic()
    first = feeds.ask(limit="10", languages="ja")
    assert time.monotonic() - began < 1.2
    assert posts(first) == [uri("p", n) for n in range(0, 20, 2)]
    feeds.ranker.instead = None
    second = feeds.ask(limit="10", languages="ja", cursor=first["cursor"])
    assert posts(second) == [uri("p", n) for n in range(20, 40, 2)], "a visit stays with its list"
    assert [page["reason"] for page in feeds.log()] == [reason, "reads on"]
    assert {page["feed"] for page in feeds.log()} == {"personal-now"}
    assert posts(feeds.ask(limit="3")) == [uri("q", n) for n in range(3)], "the next visit is personal again"


def test_what_a_reader_has_seen_does_not_come_again(feeds: Feeds) -> None:
    page = feeds.ask(limit="30")
    feeds.report(page, uri("q", 0), uri("q", 2))
    feeds.report(page, uri("q", 5))
    feeds.report(feeds.ask(by=feeds.other, limit="30"), uri("q", 1), by=feeds.other)
    feeds.now += 3600
    again = feeds.ask(limit="4")
    assert posts(again) == [uri("q", n) for n in (1, 3, 4, 6)]
    assert sorted(feeds.ranker.asked[-1]["seen"]) == [uri("q", n) for n in (0, 2, 5)]
    feeds.now += 24 * 3600
    assert posts(feeds.ask(limit="4")) == [uri("q", n) for n in range(4)]


def test_the_minutely_look_for_new_posts_leaves_no_trace(feeds: Feeds) -> None:
    page = feeds.ask(limit="1")
    assert posts(page) == [uri("q", 0)]
    assert (feeds.ranker.asked[0]["count"], feeds.ranker.asked[0]["popular"]) == (1, [])
    assert feeds.log() == feeds.log("list") == []
    assert posts(feeds.ask(limit="2", cursor=page["cursor"])) == [uri("p", 0), uri("p", 1)]


def test_readers_that_are_not_known_get_popular_posts(feeds: Feeds, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(s, "TOKEN_S", 0.2)
    popular = [uri("p", n) for n in range(5)]
    assert posts(feeds.ask(limit="5", signed=False)) == popular
    feeds.accounts.down = True
    assert posts(feeds.ask(limit="5")) == popular
    feeds.accounts.down = False

    def slow(_: str, **__: bool) -> None:
        time.sleep(1.5)

    monkeypatch.setattr(feeds.service._directory, "key", slow)
    began = time.monotonic()
    assert posts(feeds.ask(limit="5")) == popular
    assert time.monotonic() - began < 1.2
    assert feeds.log() == feeds.ranker.asked == []


def test_a_list_belongs_to_its_reader(feeds: Feeds) -> None:
    page = feeds.ask(limit="5")
    stolen = feeds.ask(by=feeds.other, limit="5", cursor=page["cursor"])
    assert posts(stolen) == [uri("p", n) for n in range(5)]
    assert feeds.log()[-1]["reason"] == "list gone"
    request = Request("GET", f"/xrpc/{s.SKELETON}", {"feed": POPULAR, "cursor": page["cursor"]})
    assert feeds.service.handle(request).status == 400


def test_a_visit_goes_on_if_storage_fails(
    feeds: Feeds, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(*_: object) -> Any:
        raise OSError("no storage")

    feeds.ask(limit="2", feed=POPULAR)
    for name in ("write", "read", "items"):
        monkeypatch.setattr(feeds.files, name, fails)
    page = feeds.ask(limit="5")
    assert posts(page) == [uri("q", n) for n in range(5)]
    assert posts(feeds.ask(limit="5", cursor=page["cursor"])) == [uri("p", n) for n in range(5)]
    for event in ("seen posts are not known", "could not read a kept list", "log failed"):
        assert event in caplog.text


def test_slow_storage_does_not_hold_up_the_answer(feeds: Feeds, monkeypatch: pytest.MonkeyPatch) -> None:
    feeds.ask(limit="2", feed=POPULAR)
    monkeypatch.setattr(p, "SEEN_S", 0.1)
    monkeypatch.setattr(p, "KEEPING_S", 0.1)
    for name in ("write", "items"):
        monkeypatch.setattr(feeds.files, name, lambda *_: time.sleep(1.5))
    began = time.monotonic()
    assert posts(feeds.ask(limit="5")) == [uri("q", n) for n in range(5)]
    assert time.monotonic() - began < 1.2


def test_without_popular_posts_there_is_still_the_list_of_the_reader(tmp_path: Path) -> None:
    feeds = Feeds(tmp_path)
    assert len(posts(feeds.ask(limit="100"))) == 60
    assert "cursor" not in feeds.ask(limit="100")
    feeds.ranker.instead = refused
    request = Request("GET", f"/xrpc/{s.SKELETON}", {"feed": OWN})
    assert feeds.service.handle(request).status == 503


def test_the_popular_feed_stays_as_it_is(feeds: Feeds) -> None:
    assert posts(feeds.ask(feed=POPULAR, limit="3")) == [uri("p", n) for n in range(3)]
    assert feeds.ranker.asked == []
    assert (feeds.log()[0]["feed"], feeds.log()[0]["reason"]) == ("popular-now", None)


def test_both_feeds_are_announced(feeds: Feeds) -> None:
    about = json.loads(feeds.service.handle(Request("GET", f"/xrpc/{s.DESCRIBE}")).body)
    check_output(s.DESCRIBE, about)
    assert about["feeds"] == [{"uri": POPULAR}, {"uri": OWN}]
    notice = feeds.service.handle(Request("GET", "/privacy")).body.decode()
    assert "<h2>If you read Personal Now</h2>" in notice
    assert "to leave out what you have seen" in notice
    assert "popular posts take turns with yours" in notice


def test_no_account_or_post_reaches_the_application_log(
    feeds: Feeds, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    feeds.report(feeds.ask(limit="5"), uri("q", 0))
    feeds.ranker.instead = refused
    feeds.ask(limit="5")
    feeds.ask(signed=False)
    written = " ".join(str(vars(each)) for each in caplog.records if each.name.startswith("live_ranking"))
    assert "no answer" in written
    assert "did:plc" not in written


def test_work_is_waited_for_only_so_long() -> None:
    assert within(5, lambda: 7) == 7
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        within(0.05, lambda: time.sleep(1.5))
    assert time.monotonic() - began < 1.2
    with pytest.raises(ZeroDivisionError):
        within(5, lambda: 1 // 0)
