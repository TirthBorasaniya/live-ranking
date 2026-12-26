"""What the functions learn from their environment."""

import os
from functools import cache
from typing import Final

import boto3
from botocore.config import Config

READER_KEY: Final = "reader-key"
ARCHIVE_KEY: Final = "jetstream-api-key"


def setting(name: str) -> str:
    """Return an environment variable, such as LIVE_RANKING_BUCKET for ``bucket``."""
    return os.environ[f"LIVE_RANKING_{name.upper()}"]


@cache
def secret(name: str) -> str:
    """Read an encrypted parameter. It is kept in memory for as long as the function's environment lives."""
    client = boto3.client(
        "ssm", config=Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 3})
    )
    answer = client.get_parameter(Name=f"{setting('secrets')}/{name}", WithDecryption=True)
    return answer["Parameter"]["Value"]
