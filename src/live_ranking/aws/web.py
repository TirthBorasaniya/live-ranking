"""The feed behind an API Gateway HTTP API.

Bluesky waits five seconds for an answer. This module therefore loads little and sets everything up while the
function starts. The libraries for tables take over a second to load and are not needed here.
"""

import base64
import os
from collections.abc import Mapping
from functools import cache
from typing import Any

import boto3
from botocore.config import Config

from live_ranking import logs
from live_ranking.aws.settings import READER_KEY, secret, setting
from live_ranking.feed.history import History
from live_ranking.feed.identity import Directory
from live_ranking.feed.lists import Lists, NoList
from live_ranking.feed.service import FeedService
from live_ranking.objects import Bucket
from live_ranking.serving.web import Request

log = logs.set_up()


@cache
def service() -> FeedService:
    """Set up the feed once for all requests that this environment answers."""
    limits = Config(connect_timeout=1, read_timeout=2, retries={"mode": "standard", "max_attempts": 2})
    bucket = Bucket(setting("bucket"), boto3.client("s3", config=limits))
    return FeedService(
        hostname=setting("hostname"),
        feed_uri=setting("feed_uri"),
        contact=setting("contact"),
        lists=Lists(bucket),
        history=History(bucket, secret(READER_KEY).encode()),
        directory=Directory(),
    )


def feed(event: Mapping[str, Any], _context: Any) -> dict[str, Any]:
    """Answer one web request, or a scheduled call that keeps the function warm."""
    if "warm" in event:
        try:
            return {"as_of": service().lists.current().as_of.isoformat()}
        except NoList:
            return {"as_of": None}
    body = event.get("body") or ""
    answer = service().handle(
        Request(
            method=event["requestContext"]["http"]["method"],
            path=event["rawPath"],
            query=event.get("queryStringParameters") or {},
            headers=event.get("headers") or {},
            body=base64.b64decode(body) if event.get("isBase64Encoded") else body.encode(),
        )
    )
    return {"statusCode": answer.status, "headers": dict(answer.headers), "body": answer.body.decode()}


if "AWS_LAMBDA_FUNCTION_NAME" in os.environ:
    service()
