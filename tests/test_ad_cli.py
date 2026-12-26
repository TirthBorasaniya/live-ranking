import json
from pathlib import Path
from typing import Any

import pytest

from ad_bidding import cli, dataset
from tests.ad_logs import ad, write_log
from tests.flink import needs_job

ADS, CLICKS = "training2nd/imp.20130606.txt.bz2", "training2nd/clk.20130606.txt.bz2"


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:
    monkeypatch.delenv(cli.DATA_VARIABLE, raising=False)
    shown = [ad(f"ad-{n}", f"20130606{n // 60:02}{n % 60:02}00000", f"viewer-{n % 5}") for n in range(600)]
    write_log(tmp_path / "raw" / ADS, shown)
    write_log(tmp_path / "raw" / CLICKS, shown[::20])

    def call(*argv: str) -> tuple[int, dict[str, Any], str]:
        code = cli.main(["--data-dir", str(tmp_path), *argv])
        output = capsys.readouterr()
        assert "viewer-" not in output.out + output.err
        return code, json.loads(output.out) if output.out else {}, output.err

    return call


@needs_job
def test_both_feature_engines_are_compared_on_training_days(run: Any, tmp_path: Path) -> None:
    dataset.store(tmp_path / "raw", tmp_path / "ads", [ADS, CLICKS])
    code, result, _ = run("parity", "--start", "2013-06-06", "--days", "2")
    assert (code, result["first_day"], result["last_day"]) == (0, "2013-06-06", "2013-06-07")
    assert (result["requests"], result["values"], result["different"]) == (600, 600 * 21, {})
    code, _, log = run("parity", "--start", "2013-06-13")
    assert code == 1, "the test days are not open to anyone"
    assert "nothing to compare" in log


def test_a_problem_is_explained(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for command in ("leak", "compare", "strategies", "speed"):
        code, _, log = run(command)
        assert code == 1
        assert "ad-bidding load" in log
    monkeypatch.setattr(dataset, "FILES", {ADS: (1, "")})
    code, _, log = run("load")
    assert code == 1
    assert f"{ADS} differs from the published file" in log
    assert cli.main(["leak"]) == 1, "no folder was named"
