"""What Moto 5.2 leaves out, although AWS does it and the rehearsal depends on it.

- The tags that a bucket is created with, and where a function logs. Terraform reads back what it sent. If
  these are missing, every run wants to change them again.
- Encoded names in a list of versions. Terraform asks for them before it empties a bucket. Without them it
  looks for files that do not exist, and starts over for ever.
- Deleting a file with a delete marker while versioning is suspended. That is the state in which Terraform
  empties a bucket.
- Conditions in the policy of a bucket. A rule that refuses unencrypted connections would refuse all. The
  address of the simulation stands for an encrypted one of AWS, so requests count as encrypted, unless their
  header "X-Forwarded-Proto" says "http".
"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch
from urllib.parse import quote
from xml.etree import ElementTree

from flask import has_request_context, request
from moto.awslambda.models import LambdaFunction
from moto.iam.access_control import IAMPolicy
from moto.s3.models import FakeBucket, FakeDeleteMarker
from moto.s3.responses import S3Response

Method = Callable[..., Any]


def _answer_like_s3(serialized: Method) -> Method:
    def complete(self: Any, answer: Any) -> Any:
        action = self.data.get("Action")
        if action == "CreateBucket" and self.body:
            tags = ElementTree.fromstring(self.body).findall("{*}Tags/{*}Tag")
            sent = {tag.findtext("{*}Key"): tag.findtext("{*}Value") for tag in tags}
            self.backend.put_bucket_tagging(self.bucket_name, sent)
        if action == "ListObjectVersions" and "encoding-type" in self.querystring:
            for each in answer.result["Versions"] + answer.result["DeleteMarkers"]:
                each["Key"] = quote(each["Key"])
            answer.result["EncodingType"] = "url"
        return serialized(self, answer)

    return complete


def _keep_log_settings(create: Method) -> Method:
    def init(self: Any, account_id: str, spec: dict[str, Any], *rest: Any, **named: Any) -> None:
        create(self, account_id, spec, *rest, **named)
        self.logging_config = spec.get("LoggingConfig")

    return init


def _report_log_settings(describe: Method) -> Method:
    def complete(self: Any, *rest: Any, **named: Any) -> dict[str, Any]:
        return {**describe(self, *rest, **named), "LoggingConfig": self.logging_config}

    return complete


def _heed_encryption(permission: Method) -> Method:
    def get_permission(self: Any, action: str, resource: str) -> Any:
        if self.policy is None:
            return permission(self, action, resource)
        plain = has_request_context() and request.headers.get("X-Forwarded-Proto") == "http"
        encrypted = "false" if plain else "true"
        rules = [
            rule
            for rule in json.loads(self.policy)["Statement"]
            if rule.get("Condition", {}).get("Bool", {}).get("aws:SecureTransport", encrypted) == encrypted
        ]
        return IAMPolicy(json.dumps({"Statement": rules})).is_action_permitted(action, resource)

    return get_permission


@contextmanager
def filled_gaps() -> Iterator[None]:
    create, describe = LambdaFunction.__init__, LambdaFunction.get_configuration
    with (
        patch.object(S3Response, "serialized", _answer_like_s3(S3Response.serialized)),
        patch.object(LambdaFunction, "__init__", _keep_log_settings(create)),
        patch.object(LambdaFunction, "get_configuration", _report_log_settings(describe)),
        patch.object(FakeDeleteMarker, "dispose", lambda self: None, create=True),
        patch.object(FakeBucket, "get_permission", _heed_encryption(FakeBucket.get_permission)),
    ):
        yield
