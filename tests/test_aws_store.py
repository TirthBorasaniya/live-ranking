"""The store on S3 and Glue, against a simulated AWS."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from pyiceberg.exceptions import CommitFailedException, ValidationException

from live_ranking.events import LIKE, to_us
from live_ranking.rows import HourRows
from live_ranking.storage.purge import purge
from live_ranking.storage.schema import SCHEMAS
from live_ranking.storage.store import HOUR, Store
from tests.helpers import START, delete, post, reaction, tid, write, write_all
from tests.simulated_aws import REGION, needs_port

pytestmark = needs_port
T = to_us(START)
H = 3_600_000_000


@pytest.fixture
def s3(bucket: str) -> Iterator[Store]:
    with Store.on_aws(bucket, bucket.replace("-", "_"), REGION) as store:
        yield store


def content(store: Store) -> dict[str, list[dict[str, Any]]]:
    return {
        name: sorted(store.table(name).scan().to_arrow().to_pylist(), key=lambda row: row["seq"])
        for name in SCHEMAS
    }


def objects(bucket: str) -> dict[str, bytes]:
    client = boto3.client("s3")
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
    keys = [found["Key"] for page in pages for found in page.get("Contents", [])]
    return {key: client.get_object(Bucket=bucket, Key=key)["Body"].read() for key in keys}


def test_a_store_on_s3_holds_the_same_as_a_local_one(s3: Store, bucket: str, tmp_path: Path) -> None:
    events = [
        post(1, T, "did:a", tid(T), "keep"),
        post(2, T + 1, "did:a", tid(T + 1), "deleted words"),
        post(3, T + 2, "did:a", tid(T + 2), "replaced words"),
        reaction(4, T + 3, "did:b", tid(T + 3), ("did:a", tid(T))),
        delete(5, T + H, "did:a", tid(T + 1)),
        post(6, T + H + 1, "did:a", tid(T + 2), "new words", kind="update"),
        delete(7, T + H + 2, "did:b", tid(T + 3), LIKE),
    ]
    soon = datetime.now(UTC) + timedelta(minutes=5)
    with Store.local(tmp_path / "data") as local:
        for store in (local, s3):
            write_all(store, START, 2, events)
            purge(store, now=START + 2 * HOUR, remove_before=soon)
        assert content(s3) == content(local)
        assert s3.ledger().keys() == local.ledger().keys()
        assert s3.stored_bytes() > 0
    left = [key for key in objects(bucket) if "/posts/data/" in key and key.endswith(".parquet")]
    assert len(left) == 1, "the replaced file is gone from the bucket"


def test_two_jobs_cannot_store_the_same_hour_on_glue(s3: Store, bucket: str) -> None:
    rows = HourRows(START)
    rows.add(post(1, T, "did:a", tid(T), "one"))
    table = rows.finish()["posts"]
    write(s3, START - HOUR, [post(1, T - H, "did:a", tid(T - H), "earlier")])

    def while_another_job_stores_it() -> Iterator[tuple[datetime, Any]]:
        with Store.on_aws(bucket, bucket.replace("-", "_"), REGION) as other:
            other.replace_hours("posts", [START], [(START, table)])
        yield START, table

    with pytest.raises((CommitFailedException, ValidationException)):
        s3.replace_hours("posts", [START], while_another_job_stores_it())
    assert len(content(s3)["posts"]) == 2
