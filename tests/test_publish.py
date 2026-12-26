import json
from typing import Any

import httpx
import pytest

from live_ranking.feed import publish as p
from live_ranking.feed.about import DESCRIPTION
from tests.lexicon import check_record

DID = f"did:plc:{'o' * 24}"
FEED = f"at://{DID}/app.bsky.feed.generator/popular-now"


class Network:
    """The operator's account server and the feed service."""

    def __init__(self) -> None:
        self.record: dict[str, Any] | None = None
        self.identity = {"id": "did:web:feed.test"}
        self.feeds = [{"uri": FEED}]
        self.posts = [{"post": "at://a"}]
        self.authorized: list[tuple[str, bool]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.authorized.append((request.url.host, "authorization" in request.headers))
        method = request.url.path.rpartition("/")[2]
        if request.url.host == "feed.test":
            answers = {
                "did.json": self.identity,
                "app.bsky.feed.describeFeedGenerator": {"feeds": self.feeds},
                "app.bsky.feed.getFeedSkeleton": {"feed": self.posts},
            }
            return httpx.Response(200, json=answers[method])
        body = json.loads(request.content) if request.content else {}
        if method == "com.atproto.server.createSession":
            if body["password"] != "app-password":  # pragma: allowlist secret
                return httpx.Response(
                    401, json={"error": "AuthenticationRequired", "message": "Invalid password"}
                )
            return httpx.Response(200, json={"did": DID, "accessJwt": "token"})
        assert request.headers["authorization"] == "Bearer token"
        if method == "com.atproto.repo.getRecord":
            found = httpx.Response(200, json={"uri": FEED, "value": self.record})
            return found if self.record else httpx.Response(400, json={"error": "RecordNotFound"})
        if method == "com.atproto.repo.putRecord":
            self.record = body["record"]
        if method == "com.atproto.repo.deleteRecord":
            self.record = None
        return httpx.Response(200, json={})

    def account(self, password: str = "app-password") -> p.Account:
        return p.Account("operator.test", password, transport=httpx.MockTransport(self))


def test_publishes_a_record_that_follows_the_definition() -> None:
    network = Network()
    address = network.account().publish("feed.test")
    assert address == "https://bsky.app/profile/operator.test/feed/popular-now"
    record = network.record
    assert record is not None
    check_record("app.bsky.feed.generator", record)
    assert (record["did"], record["acceptsInteractions"]) == ("did:web:feed.test", True)
    assert "https://feed.test/privacy" in record["description"]


def test_a_description_with_the_longest_host_name_still_fits() -> None:
    host = "a1b2c3d4e5.execute-api.ap-southeast-2.amazonaws.com"
    assert len(DESCRIPTION.format(privacy=f"https://{host}/privacy")) <= 300


def test_moving_the_service_keeps_the_age_and_the_picture() -> None:
    network = Network()
    network.record = {
        "createdAt": "2026-01-01T00:00:00Z",
        "avatar": {"$type": "blob"},
        "did": "did:web:old.test",
    }
    network.account().publish("feed.test")
    assert network.record["did"] == "did:web:feed.test"
    assert (network.record["createdAt"], network.record["avatar"]) == (
        "2026-01-01T00:00:00Z",
        {"$type": "blob"},
    )


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"identity": {"id": "did:web:other.test"}}, "another identity"),
        ({"feeds": [{"uri": "at://did:plc:x/app.bsky.feed.generator/popular-now"}]}, "not set up for"),
        ({"posts": []}, "no posts"),
    ],
)
def test_a_service_that_does_not_work_is_not_announced(changes: dict[str, Any], reason: str) -> None:
    network = Network()
    vars(network).update(changes)
    with pytest.raises(p.NotPublished, match=reason):
        network.account().publish("feed.test")
    assert network.record is None


def test_the_feed_service_never_sees_the_authorization_of_the_account() -> None:
    network = Network()
    network.account().publish("feed.test")
    assert {sent for host, sent in network.authorized if host == "feed.test"} == {False}


def test_a_wrong_password_is_reported_with_the_reason() -> None:
    with pytest.raises(p.NotPublished, match="Invalid password"):
        Network().account("wrong")


def test_withdrawing_removes_the_record() -> None:
    network = Network()
    account = network.account()
    account.publish("feed.test")
    account.withdraw()
    assert network.record is None
