"""The additions to the simulated AWS. A mistake in them would look like one in the infrastructure."""

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote_plus

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from tests.moto_gaps import filled_gaps
from tests.simulated_aws import REGION

ACCOUNT = "123456789012"
BUCKET = "live-ranking-files"
TAGS = [{"Key": "project", "Value": "live-ranking"}]


@pytest.fixture(autouse=True)
def _aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with filled_gaps(), mock_aws():
        yield


@pytest.fixture
def s3() -> Any:
    client: Any = boto3.client("s3")
    client.create_bucket(
        Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION, "Tags": TAGS}
    )
    return client


def test_a_new_bucket_keeps_its_tags(s3: Any) -> None:
    control: Any = boto3.client("s3control")
    found = control.list_tags_for_resource(AccountId=ACCOUNT, ResourceArn=f"arn:aws:s3:::{BUCKET}")
    assert found["Tags"] == TAGS


def test_a_bucket_can_be_emptied_the_way_terraform_does_it(s3: Any) -> None:
    key = "posts/data/seen_hour=2026-12-01T17%3A00%3A00%2B00%3A00/0.parquet"
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    for body in (b"one", b"two"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=body)
    s3.delete_object(Bucket=BUCKET, Key=key)
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Suspended"})

    listed = s3.list_object_versions(Bucket=BUCKET, EncodingType="url")["Versions"]
    versions = [{"Key": unquote_plus(each["Key"]), "VersionId": each["VersionId"]} for each in listed]
    assert [each["Key"] for each in versions] == [key, key]
    s3.delete_objects(Bucket=BUCKET, Delete={"Objects": versions})
    s3.delete_bucket(Bucket=BUCKET)  # refused if anything is left
    assert s3.list_buckets()["Buckets"] == []


def test_clients_that_decode_names_get_the_stored_ones(s3: Any) -> None:
    s3.put_object(Bucket=BUCKET, Key="a%3Ab+c.json", Body=b"")
    assert s3.list_object_versions(Bucket=BUCKET)["Versions"][0]["Key"] == "a%3Ab+c.json"


def test_a_rule_about_encryption_applies_only_to_the_connections_it_names(s3: Any) -> None:
    def refuse(encrypted: str) -> None:
        rule = {
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": f"arn:aws:s3:::{BUCKET}/*",
            "Condition": {"Bool": {"aws:SecureTransport": encrypted}},
        }
        s3.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps({"Version": "2012-10-17", "Statement": [rule]}))

    refuse("false")
    s3.put_object(Bucket=BUCKET, Key="a", Body=b"one")
    refuse("true")
    with pytest.raises(ClientError, match="403"):
        s3.put_object(Bucket=BUCKET, Key="a", Body=b"two")


def test_a_function_reports_where_it_logs() -> None:
    who = {"Service": "lambda.amazonaws.com"}
    rule = {"Effect": "Allow", "Principal": who, "Action": "sts:AssumeRole"}
    trust = json.dumps({"Version": "2012-10-17", "Statement": [rule]})
    role = boto3.client("iam").create_role(RoleName="r", AssumeRolePolicyDocument=trust)["Role"]["Arn"]
    functions: Any = boto3.client("lambda")
    logging = {"LogFormat": "Text", "LogGroup": "/aws/lambda/f"}
    image = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/live-ranking:1"
    functions.create_function(
        FunctionName="f", PackageType="Image", Code={"ImageUri": image}, Role=role, LoggingConfig=logging
    )
    assert functions.get_function(FunctionName="f")["Configuration"]["LoggingConfig"] == logging
