"""The web function as Lambda calls it, with simulated storage and secrets."""

import base64
import json
import subprocess
import sys
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from live_ranking.feed.lists import Entry, compose, publish
from live_ranking.feed.service import DESCRIBE, INTERACTIONS, SKELETON
from live_ranking.objects import Bucket
from tests.helpers import START

FEED = "at://did:plc:oooooooooooooooooooooooo/app.bsky.feed.generator/popular-now"
SETTINGS = {
    "LIVE_RANKING_BUCKET": "feed-files",
    "LIVE_RANKING_SECRETS": "/live-ranking",
    "LIVE_RANKING_HOSTNAME": "abc.execute-api.us-east-2.amazonaws.com",
    "LIVE_RANKING_FEED_URI": FEED,
    "LIVE_RANKING_CONTACT": "operator.test",
    "AWS_DEFAULT_REGION": "us-east-2",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",  # pragma: allowlist secret
}


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        place = {"LocationConstraint": "us-east-2"}
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="feed-files", CreateBucketConfiguration=place)  # type: ignore[arg-type]
        boto3.client("ssm").put_parameter(
            Name="/live-ranking/reader-key", Value="k" * 43, Type="SecureString"
        )
        from live_ranking.aws import settings, web

        settings.secret.cache_clear()
        web.service.cache_clear()
        yield web
        settings.secret.cache_clear()
        web.service.cache_clear()


def event(method: str, path: str, query: dict[str, str] | None = None, **more: Any) -> dict[str, Any]:
    """A request in the form that an HTTP API passes to a function, payload version 2.0."""
    return {
        "version": "2.0",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"accept": "*/*", "host": SETTINGS["LIVE_RANKING_HOSTNAME"]},
        "requestContext": {"http": {"method": method, "path": path}, "stage": "$default"},
        "isBase64Encoded": False,
        **({"queryStringParameters": query} if query else {}),
        **more,
    }


def test_answers_in_the_form_that_the_gateway_expects(web: Any) -> None:
    entries = [Entry(f"at://did:plc:{'p' * 24}/app.bsky.feed.post/{n}", 9.0 - n, ("en",)) for n in range(5)]
    publish(Bucket("feed-files", boto3.client("s3")), compose(START, "popular-1", entries, per_author=9))
    answer = web.feed(event("GET", f"/xrpc/{SKELETON}", {"feed": FEED, "limit": "2"}), None)
    assert answer["statusCode"] == 200
    assert answer["headers"]["content-type"] == "application/json"
    assert [post["post"][-1] for post in json.loads(answer["body"])["feed"]] == ["0", "1"]
    about = json.loads(web.feed(event("GET", f"/xrpc/{DESCRIBE}"), None)["body"])
    assert about["did"] == f"did:web:{SETTINGS['LIVE_RANKING_HOSTNAME']}"


def test_reads_a_body_that_the_gateway_encoded(web: Any) -> None:
    body = base64.b64encode(b'{"interactions": []}').decode()
    answer = web.feed(event("POST", f"/xrpc/{INTERACTIONS}", body=body, isBase64Encoded=True), None)
    assert answer["statusCode"] == 401
    answer = web.feed(event("POST", f"/xrpc/{INTERACTIONS}"), None)
    assert answer["statusCode"] == 401


def test_the_scheduled_call_loads_the_list(web: Any) -> None:
    assert web.feed({"warm": True}, None) == {"as_of": None}
    entries = [Entry(f"at://did:plc:{'p' * 24}/app.bsky.feed.post/1", 1.0, ())]
    publish(Bucket("feed-files", boto3.client("s3")), compose(START, "popular-1", entries, per_author=9))
    assert web.feed({"warm": True}, None) == {"as_of": START.isoformat()}


def test_starting_does_not_load_the_libraries_for_tables() -> None:
    """Bluesky gives up after five seconds, and these take longer to load than everything else together."""
    code = "import sys, live_ranking.aws.web; print(*sorted(m for m in sys.modules if '.' not in m))"
    loaded = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.split()
    assert "boto3" in loaded
    assert not {"duckdb", "pyarrow", "pyiceberg", "pydantic", "libipld", "websockets"} & set(loaded)
