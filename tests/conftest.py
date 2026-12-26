import logging
import uuid
from collections.abc import Iterator
from pathlib import Path

import boto3
import pytest
from hypothesis import HealthCheck, settings

from live_ranking.logs import JsonLines
from live_ranking.storage.current import DUCKDB
from live_ranking.storage.store import Store
from tests.simulated_aws import REGION, simulated_aws

# Starting a thread pool for a handful of rows costs more than the query.
DUCKDB["threads"] = 1

# How long an example takes says more about the computer than about the code.
settings.register_profile("any computer", deadline=None, suppress_health_check=[HealthCheck.too_slow])
settings.load_profile("any computer")


@pytest.fixture(autouse=True)
def _log_as_before() -> Iterator[None]:
    """Commands and jobs redirect the log lines of the package. Tests that read them need the original way."""
    yield
    log = logging.getLogger("live_ranking")
    for handler in [each for each in log.handlers if isinstance(each.formatter, JsonLines)]:
        log.removeHandler(handler)
    log.propagate = True


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.local(tmp_path / "data") as opened:
        yield opened


@pytest.fixture(scope="session")
def cloud() -> Iterator[dict[str, str]]:
    with simulated_aws() as environment:
        yield environment


@pytest.fixture
def bucket(cloud: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> str:
    """An empty bucket with a database of the same name, and the environment to reach them."""
    for name, value in cloud.items():
        monkeypatch.setenv(name, value)
    name = f"test-{uuid.uuid4().hex[:12]}"
    boto3.client("s3").create_bucket(
        Bucket=name,
        CreateBucketConfiguration={"LocationConstraint": REGION},  # type: ignore[typeddict-item]
    )
    boto3.client("glue").create_database(DatabaseInput={"Name": name.replace("-", "_")})
    return name
