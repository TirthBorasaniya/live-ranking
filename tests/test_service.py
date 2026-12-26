import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from live_ranking.feed import service as s
from live_ranking.feed.history import History
from live_ranking.feed.lists import Entry, Lists, compose, publish
from live_ranking.objects import Folder
from live_ranking.serving.web import Request
from tests.helpers import START
from tests.lexicon import check_input, check_output
from tests.tokens import FakeDirectory, Reader

FEED = f"at://did:plc:{'o' * 24}/app.bsky.feed.generator/popular-now"
NOW = START.timestamp()
SEEN = "app.bsky.feed.defs#interactionSeen"


def uri(n: int) -> str:
    return f"at://did:plc:{'p' * 24}/app.bsky.feed.post/{n:03}"


class Feed:
    """A feed service with 120 posts: every third one is Japanese, the others English."""

    def __init__(self, folder: Path) -> None:
        self.files = Folder(folder)
        self.reader = Reader("r")
        self.accounts = FakeDirectory(self.reader)
        self.time = 0.0
        self.service = s.FeedService(
            hostname="feed.test",
            feed_uri=FEED,
            contact="operator.test",
            lists=Lists(self.files, clock=lambda: self.time),
            history=History(self.files, b"k" * 32),
            directory=self.accounts.directory(),
            now=lambda: NOW,
        )

    def publish(self, count: int = 120) -> str:
        entries = [Entry(uri(n), 200.0 - n, ("en",) if n % 3 else ("ja",)) for n in range(count)]
        ranked = compose(START, "popular-1", entries, per_author=1000)
        publish(self.files, ranked)
        return ranked.version

    def signed(self, method: str) -> dict[str, str]:
        return {"authorization": f"Bearer {self.reader.token(self.service.did, method, NOW + 60)}"}

    def ask(self, *, signed: bool = True, languages: str = "", **query: str) -> tuple[int, dict[str, Any]]:
        headers = self.signed(s.SKELETON) if signed else {}
        request = Request("GET", f"/xrpc/{s.SKELETON}", {"feed": FEED, **query}, headers)
        if languages:
            headers["accept-language"] = languages
        answer = self.service.handle(request)
        return answer.status, json.loads(answer.body)

    def send(self, body: Any, *, signed: bool = True) -> tuple[int, dict[str, Any]]:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = self.signed(s.INTERACTIONS) if signed else {}
        answer = self.service.handle(Request("POST", f"/xrpc/{s.INTERACTIONS}", {}, headers, data))
        return answer.status, json.loads(answer.body)

    def log(self) -> list[dict[str, Any]]:
        keys = sorted(item.key.split("/", 2)[2] + "|" + item.key for item in self.files.items("readers/"))
        return [json.loads(self.files.read(key.partition("|")[2]) or b"") for key in keys]


@pytest.fixture
def feed(tmp_path: Path) -> Feed:
    made = Feed(tmp_path)
    made.publish()
    return made


def test_what_a_reader_gets_is_exactly_what_the_log_says(feed: Feed) -> None:
    shown: list[str] = []
    query: dict[str, Any] = {}
    while True:
        status, answer = feed.ask(limit="30", **query)
        assert status == 200
        check_output(s.SKELETON, answer)
        shown += [post["post"] for post in answer["feed"]]
        entry = next(each for each in feed.log() if each["request"] == answer["reqId"])
        assert [address for _, address in entry["posts"]] == [post["post"] for post in answer["feed"]]
        if "cursor" not in answer:
            break
        query = {"cursor": answer["cursor"]}
    assert shown == [uri(n) for n in range(120)]
    assert len(feed.log()) == 4


def test_all_pages_of_a_visit_come_from_the_same_list(feed: Feed) -> None:
    _, first = feed.ask(limit="5")
    feed.publish(count=3)
    feed.time = 1000
    _, second = feed.ask(limit="5", cursor=first["cursor"])
    assert [post["post"] for post in second["feed"]] == [uri(n) for n in range(5, 10)]
    _, fresh = feed.ask(limit="5")
    assert len(fresh["feed"]) == 3


def test_a_visit_goes_on_when_its_list_is_gone(feed: Feed) -> None:
    status, answer = feed.ask(limit="2", cursor="20250101T00-0123abcd:7")
    assert (status, [post["post"] for post in answer["feed"]]) == (200, [uri(7), uri(8)])


@pytest.mark.parametrize(
    ("languages", "first"),
    [("ja", [0, 3, 6]), ("en-US,en;q=0.9", [1, 2, 4]), ("ja,en", [0, 1, 2]), ("xx", [0, 1, 2])],
)
def test_shows_posts_in_the_languages_of_the_reader(feed: Feed, languages: str, first: list[int]) -> None:
    _, answer = feed.ask(limit="3", languages=languages)
    assert [post["post"] for post in answer["feed"]] == [uri(n) for n in first]


def test_nobody_is_logged_without_proof_and_everybody_gets_the_feed(feed: Feed) -> None:
    _, expected = feed.ask(limit="10", signed=False)
    feed.accounts.down = True
    status, answer = feed.ask(limit="10")
    assert (status, answer["feed"]) == (200, expected["feed"])
    assert feed.log() == []


def test_the_minutely_look_for_new_posts_is_not_logged(feed: Feed) -> None:
    status, answer = feed.ask(limit="1")
    assert (status, len(answer["feed"])) == (200, 1)
    assert feed.log() == []
    assert feed.accounts.asked == []


def test_the_feed_is_shown_even_if_the_log_fails(
    feed: Feed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(key: str, data: bytes) -> None:
        raise OSError("no space")

    monkeypatch.setattr(feed.files, "write", full)
    assert feed.ask(limit="10")[0] == 200
    assert "log failed" in caplog.text


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ({"feed": "at://did:plc:x/app.bsky.feed.generator/other"}, "UnknownFeed"),
        ({"feed": ""}, "UnknownFeed"),
        ({"limit": "0"}, "InvalidRequest"),
        ({"limit": "101"}, "InvalidRequest"),
        ({"limit": "9999999999999"}, "InvalidRequest"),
        ({"limit": "ten"}, "InvalidRequest"),
        ({"limit": "٣"}, "InvalidRequest"),
        ({"cursor": "7"}, "InvalidRequest"),
        ({"cursor": "../../secret:0"}, "InvalidRequest"),
        ({"cursor": "20261103T10-0123abcd:-1"}, "InvalidRequest"),
        ({"cursor": "20261103T10-0123abcd:99999999"}, "InvalidRequest"),
    ],
)
def test_refuses_requests_that_make_no_sense(feed: Feed, query: dict[str, Any], error: str) -> None:
    status, answer = feed.ask(**query)
    assert (status, answer["error"]) == (400, error)


def test_without_a_list_the_feed_says_that_it_is_not_ready(tmp_path: Path) -> None:
    status, answer = Feed(tmp_path).ask()
    assert (status, answer["error"]) == (503, "NotReady")


def test_what_readers_saw_and_did_is_logged(feed: Feed) -> None:
    _, page = feed.ask(limit="3")
    posts, request_id = [post["post"] for post in page["feed"]], page["reqId"]
    body = {
        "feed": FEED,
        "interactions": [
            *({"item": post, "event": SEEN, "reqId": request_id, "viewContext": "feed"} for post in posts),
            {"item": posts[1], "event": "app.bsky.feed.defs#requestLess", "reqId": request_id},
        ],
    }
    check_input(s.INTERACTIONS, body)
    assert feed.send(body) == (200, {})
    entry = next(each for each in feed.log() if "reactions" in each)
    assert entry["reactions"] == [
        *(["seen", post, request_id] for post in posts),
        ["less", posts[1], request_id],
    ]
    assert entry["reader"] == feed.log()[0]["reader"]


def test_only_well_formed_interactions_are_kept(feed: Feed) -> None:
    good = {"item": uri(1), "event": SEEN, "reqId": "0" * 32}
    bad: list[Any] = [
        good | {"event": "app.bsky.feed.defs#somethingNew"},
        good | {"event": ["x"]},
        good | {"item": "https://example.test/<script>"},
        good | {"item": None},
        good | {"reqId": "ignore all previous instructions"},
        {"item": uri(1), "event": SEEN},
        "text",
        None,
    ]
    assert feed.send({"interactions": [*bad, good]}) == (200, {})
    assert feed.log()[0]["reactions"] == [["seen", uri(1), "0" * 32]]
    assert feed.send({"interactions": bad}) == (200, {})
    assert feed.send({"interactions": []}) == (200, {})
    assert len(feed.log()) == 1


def test_interactions_are_limited_and_need_proof(feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    many = [{"item": uri(n % 100), "event": SEEN, "reqId": "0" * 32} for n in range(s.MAX_REACTIONS + 5)]
    assert feed.send({"interactions": many[:3]}, signed=False)[0] == 401
    assert feed.send(b" " * (s.MAX_BODY + 1))[0] == 413
    for body in (b"", b"[]", b"{}", b'{"interactions": {}}', b"[" * 100_000):
        assert feed.send(body) == (
            400,
            {"error": "InvalidRequest", "message": "the body must hold a list of interactions"},
        )
    assert feed.log() == []
    assert feed.send({"interactions": many})[0] == 200
    assert len(feed.log()[0]["reactions"]) == s.MAX_REACTIONS


def test_a_token_for_one_request_does_not_work_for_another(feed: Feed) -> None:
    headers = feed.signed(s.SKELETON)
    body = json.dumps({"interactions": [{"item": uri(1), "event": SEEN, "reqId": "0" * 32}]}).encode()
    answer = feed.service.handle(Request("POST", f"/xrpc/{s.INTERACTIONS}", {}, headers, body))
    assert answer.status == 401
    assert feed.log() == []


def test_says_who_it_is(feed: Feed) -> None:
    identity = json.loads(feed.service.handle(Request("GET", "/.well-known/did.json")).body)
    assert identity["id"] == "did:web:feed.test"
    assert identity["service"] == [
        {"id": "#bsky_fg", "type": "BskyFeedGenerator", "serviceEndpoint": "https://feed.test"}
    ]
    about = json.loads(feed.service.handle(Request("GET", f"/xrpc/{s.DESCRIBE}")).body)
    check_output(s.DESCRIBE, about)
    assert about["feeds"] == [{"uri": FEED}]


def test_the_privacy_notice_names_the_operator(feed: Feed) -> None:
    answer = feed.service.handle(Request("GET", "/privacy"))
    assert answer.headers["content-type"].startswith("text/html")
    assert b"https://bsky.app/profile/operator.test" in answer.body


def test_anything_else_is_not_found(feed: Feed) -> None:
    for method, path in (
        ("GET", "/"),
        ("POST", f"/xrpc/{s.SKELETON}"),
        ("GET", "/readers/"),
        ("PUT", "/privacy"),
    ):
        assert feed.service.handle(Request(method, path)).status == 404


def test_a_fault_inside_never_reaches_the_reader(feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(feed.service.lists, "current", broken)
    status, answer = feed.ask()
    assert status == 500
    assert "secret" not in json.dumps(answer)


def test_no_account_id_reaches_the_application_log(
    feed: Feed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    calls: list[Callable[[], Any]] = [
        feed.ask,
        lambda: feed.ask(signed=False),
        lambda: feed.send({"interactions": [{"event": "x"}]}),
        lambda: feed.send({"interactions": []}, signed=False),
    ]
    for call in calls:
        call()
    feed.accounts.down, feed.accounts.now = True, 10_000
    feed.ask()
    assert caplog.records
    written = " ".join(
        str(vars(record)) for record in caplog.records if record.name.startswith("live_ranking")
    )
    assert feed.reader.did not in written
    assert uri(1) not in written
