import json
from typing import Any

import pytest

from live_ranking import logs


def the_line(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    (line,) = capsys.readouterr().err.splitlines()
    found = json.loads(line)
    assert isinstance(found, dict)
    return found


def test_a_line_is_one_json_object_with_the_extra_values(capsys: pytest.CaptureFixture[str]) -> None:
    logs.set_up().info("hour stored", extra={"events": 5, "hour": "10:00"})
    line = the_line(capsys)
    assert line["time"].endswith("+00:00")
    assert (line["level"], line["event"]) == ("INFO", "hour stored")
    assert (line["events"], line["hour"]) == (5, "10:00")


def test_an_unexpected_error_is_located_but_not_quoted(capsys: pytest.CaptureFixture[str]) -> None:
    log = logs.set_up()
    try:
        raise ValueError("bad request from did:plc:secret")
    except ValueError:
        log.exception("request failed")
    line = the_line(capsys)
    assert line["kind"] == "ValueError"
    assert line["places"][0].startswith("test_logs.py:")
    assert "did:plc" not in json.dumps(line)
