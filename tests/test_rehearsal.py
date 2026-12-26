"""Builds the whole infrastructure in a simulated AWS, runs the functions with the settings they get there,
and tears everything down again. Needs Terraform."""

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from live_ranking.events import to_us
from live_ranking.feed.lists import Entry, compose, publish
from live_ranking.feed.service import SKELETON
from live_ranking.objects import Bucket
from live_ranking.storage.store import Store
from tests.helpers import START, post, tid, write
from tests.moto_gaps import filled_gaps
from tests.simulated_aws import REGION, needs_port, simulated_aws

pytestmark = [
    needs_port,
    pytest.mark.skipif(not shutil.which("terraform") and "CI" not in os.environ, reason="needs Terraform"),
]
PUBLISHER = "did:plc:" + "a" * 24
VARIABLES = {
    "image_tag": "0123456789ab",
    "publisher_did": PUBLISHER,
    "contact": "operator.test",
    "alarm_email": "operator@example.com",
    "jetstream_api_key": "archive-key",  # pragma: allowlist secret
}
# The simulation finds buckets by path, and cannot read back whom a budget notifies.
OVERRIDE = """
provider "aws" {
  s3_use_path_style = true
}

resource "aws_budgets_budget" "monthly" {
  count = 0
}
"""


class Terraform:
    def __init__(self, folder: Path, environment: dict[str, str]) -> None:
        self.folder = folder
        settings = {f"TF_VAR_{name}": value for name, value in VARIABLES.items()}
        self.environment = {**os.environ, **environment, **settings, "TF_IN_AUTOMATION": "1"}

    def __call__(self, *arguments: str) -> str:
        done = subprocess.run(
            ["terraform", *arguments],
            cwd=self.folder,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=600,  # the provider repeats some requests without a limit
        )
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-6000:]
        return done.stdout


@pytest.fixture
def terraform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Terraform]:
    folder = tmp_path / "infra"
    shutil.copytree(
        Path(__file__).parent.parent / "infra",
        folder,
        ignore=shutil.ignore_patterns(".terraform", "*.tfstate*"),
    )
    (folder / "rehearsal_override.tf").write_text(OVERRIDE)
    with filled_gaps(), simulated_aws() as environment:
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        # S3 Control puts the account id in front of any host, and 123456789012.127.0.0.1 cannot be resolved.
        # The provider connects directly to loopback addresses only and sends all other hosts to its proxy.
        # The server of the simulation accepts such requests, so it can be that proxy.
        run = Terraform(folder, {**environment, "http_proxy": environment["AWS_ENDPOINT_URL"]})
        run("init", "-input=false")
        yield run


def resources() -> dict[str, list[str]]:
    """Return what exists in the account, by kind."""

    def client(name: str) -> Any:
        return boto3.client(name, region_name=REGION)  # type: ignore[call-overload]

    found = {
        "buckets": [each["Name"] for each in client("s3").list_buckets()["Buckets"]],
        "functions": [each["FunctionName"] for each in client("lambda").list_functions()["Functions"]],
        "roles": [each["RoleName"] for each in client("iam").list_roles()["Roles"]],
        "logs": [each["logGroupName"] for each in client("logs").describe_log_groups()["logGroups"]],
        "schedules": [each["Name"] for each in client("scheduler").list_schedules()["Schedules"]],
        "apis": [each["Name"] for each in client("apigatewayv2").get_apis()["Items"]],
        "secrets": [each["Name"] for each in client("ssm").describe_parameters()["Parameters"]],
        "topics": [each["TopicArn"] for each in client("sns").list_topics()["Topics"]],
        "alarms": [each["AlarmName"] for each in client("cloudwatch").describe_alarms()["MetricAlarms"]],
        "images": [each["repositoryName"] for each in client("ecr").describe_repositories()["repositories"]],
        "databases": [each["Name"] for each in client("glue").get_databases()["DatabaseList"]],
    }
    return {kind: names for kind, names in found.items() if names}


def test_everything_is_built_works_together_and_can_be_removed(
    terraform: Terraform, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = resources()  # other tests in this process share the memory of the simulation
    terraform("apply", "-auto-approve", "-input=false")
    outputs = {name: each["value"] for name, each in json.loads(terraform("output", "-json")).items()}
    built = resources()
    assert len(built["functions"]) == 6
    assert len(built["schedules"]) == 6
    assert "No changes." in terraform("plan", "-input=false"), "a second run must not change anything"

    state = (terraform.folder / "terraform.tfstate").read_text()
    reader_key = boto3.client("ssm").get_parameter(Name="/live-ranking/reader-key", WithDecryption=True)
    assert reader_key["Parameter"]["Value"] not in state
    assert "archive-key" not in state

    # The functions get exactly the settings that Terraform gave them.
    from live_ranking.aws import settings, web

    def settings_of(function: str) -> None:
        settings.secret.cache_clear()
        web.service.cache_clear()
        found = boto3.client("lambda").get_function_configuration(FunctionName=f"live-ranking-{function}")
        for name, value in found["Environment"]["Variables"].items():
            monkeypatch.setenv(name, value)

    settings_of("collect")
    now = to_us(START)
    with Store.on_aws(outputs["bucket"], outputs["database"], REGION) as store:
        write(store, START, [post(1, now, "did:a", tid(now), "text")])
        assert list(store.ledger()) == [START]
    entries = [Entry(f"at://{PUBLISHER}/app.bsky.feed.post/{n}", 9.0, ()) for n in range(3)]
    publish(Bucket(outputs["bucket"], boto3.client("s3")), compose(START, "popular-1", entries, per_author=9))

    # Requests to the simulation count as encrypted, like those to AWS. The bucket refuses all others.
    unencrypted = boto3.client("s3")
    unencrypted.meta.events.register(
        "before-sign.s3",
        lambda request, **_: request.headers.add_header("X-Forwarded-Proto", "http"),
    )
    with pytest.raises(ClientError, match="403"):
        unencrypted.put_object(Bucket=outputs["bucket"], Key="feed/unencrypted", Body=b"")

    settings_of("feed")
    event = {
        "rawPath": f"/xrpc/{SKELETON}",
        "requestContext": {"http": {"method": "GET"}},
        "queryStringParameters": {"feed": f"at://{PUBLISHER}/app.bsky.feed.generator/popular-now"},
    }
    answer = web.feed(event, None)
    assert (answer["statusCode"], len(json.loads(answer["body"])["feed"])) == (200, 3)
    assert web.service().did == f"did:web:{outputs['feed_hostname']}"

    # A destroy by mistake stops at the full bucket, and everything can be repaired without losing anything.
    with pytest.raises(AssertionError, match="BucketNotEmpty"):
        terraform("destroy", "-auto-approve", "-input=false")
    terraform.environment["TF_VAR_allow_teardown"] = "true"
    terraform("apply", "-auto-approve", "-input=false")
    with Store.on_aws(outputs["bucket"], outputs["database"], REGION) as store:
        assert list(store.ledger()) == [START]
    again = boto3.client("ssm").get_parameter(Name="/live-ranking/reader-key", WithDecryption=True)
    assert again["Parameter"]["Value"] == reader_key["Parameter"]["Value"]

    terraform("destroy", "-auto-approve", "-input=false")
    assert resources() == before
