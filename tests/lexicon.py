"""Checks values against Bluesky's own definitions of its requests and records."""

import json
import re
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).parent / "fixtures" / "lexicons"
FORMATS = {
    "at-uri": r"at://did:[a-z]+:[A-Za-z0-9._:%-]+/[a-zA-Z0-9.-]+/[A-Za-z0-9._:~-]+",
    "did": r"did:[a-z]+:[A-Za-z0-9._:%-]+",
    "datetime": r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)",
}


def definition(ref: str, inside: str = "") -> tuple[str, dict[str, Any]]:
    """Return the document id and the content of "document#name", "document" or "#name"."""
    document, _, name = ref.partition("#")
    document = document or inside
    return document, json.loads((FOLDER / f"{document}.json").read_text())["defs"][name or "main"]


def check_output(method: str, value: Any) -> None:
    check(value, definition(method)[1]["output"]["schema"], method, "answer")


def check_input(method: str, value: Any) -> None:
    check(value, definition(method)[1]["input"]["schema"], method, "body")


def check_record(collection: str, value: Any) -> None:
    check(value, definition(collection)[1]["record"], collection, "record")


def check(value: Any, schema: dict[str, Any], document: str, path: str) -> None:
    """Fail with the path of the first value that a server with strict checks would refuse."""
    kind = schema["type"]
    if kind == "ref":
        document, schema = definition(schema["ref"], document)
        check(value, schema, document, path)
    elif kind == "object":
        assert isinstance(value, dict), path
        for name in schema.get("required", []):
            assert name in value, f"{path}.{name} is missing"
        for name, inner in schema.get("properties", {}).items():
            if name in value:
                check(value[name], inner, document, f"{path}.{name}")
    elif kind == "array":
        assert isinstance(value, list), path
        for number, item in enumerate(value):
            check(item, schema["items"], document, f"{path}[{number}]")
    elif kind == "string":
        assert isinstance(value, str), path
        assert len(value.encode()) <= schema.get("maxLength", 10**9), f"{path} is too long"
        assert len(value) <= schema.get("maxGraphemes", 10**9), f"{path} has too many characters"
        if pattern := FORMATS.get(schema.get("format", "")):
            assert re.fullmatch(pattern, value), f"{path} is not a {schema['format']}: {value}"
    elif kind == "boolean":
        assert isinstance(value, bool), path
    elif kind == "integer":
        assert isinstance(value, int), path
    else:
        raise NotImplementedError(f"{path}: {kind}")
