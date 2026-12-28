"""How settings are chosen, on made-up days in the place of the real ones."""

import json
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from live_ranking.events import Event, HourUnavailable, to_us
from live_ranking.ranking import cases, choose, cli
from live_ranking.ranking.choose import one_after_the_other
from live_ranking.ranking.methods import CHOICES
from live_ranking.ranking.protocol import DAY, HISTORY_DAY, SETTINGS_DAY
from live_ranking.storage.store import Store
from tests.memory import MemoryStore
from tests.tastes import Tastes


@dataclass(frozen=True)
class Settings:
    width: int = 2
    depth: int = 1
    speed: float = 0.5


def test_settings_are_tried_one_after_the_other() -> None:
    asked: list[Settings] = []

    def early(options: Mapping[str, Settings]) -> dict[str, tuple[float, float]]:
        asked.extend(options.values())
        return {name: (each.width * 10 - each.depth, -each.width) for name, each in options.items()}

    best, tried = one_after_the_other(Settings(), {"width": (1, 2, 3), "depth": (1, 0, 2)}, early)
    assert best == Settings(width=3, depth=0)
    assert asked == [Settings(1), Settings(2), Settings(3), Settings(3, 0), Settings(3, 2)], "each only once"
    assert [(each["setting"], each["value"], each["ndcg"], each["chosen"]) for each in tried] == [
        ("width", 1, 9, False), ("width", 2, 19, False), ("width", 3, 29, True),
        ("depth", 1, 29, False), ("depth", 0, 30, True), ("depth", 2, 28, False),
    ]  # fmt: skip


@pytest.fixture(scope="module")
def made_up() -> Iterator[Store]:
    """Four days up to the settings day, in which readers have tastes. Cases begin in three hours only."""
    tastes = Tastes.draw(0.8, days=4, readers=200, posts=600, likes=5000)

    def load(con: Any, store: Store, start: datetime, end: datetime) -> None:
        tastes.fill(con, HISTORY_DAY)
        for table in ("posts", "likes"):
            con.execute(f"DELETE FROM {table} WHERE since_us NOT BETWEEN ? AND ?", [to_us(start), to_us(end)])

    days = [Event(1, to_us(day), "did:x", "account") for day in (HISTORY_DAY, SETTINGS_DAY + DAY)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(choose, "load", load)
        patch.setattr(cases, "draw", partial(cases.draw, percent=100))
        patch.setattr(cases, "CASE_HOURS", range(12, 15))
        patch.setitem(choose._DATABASE, "threads", 1)
        yield cast(Store, MemoryStore(days))


@pytest.fixture(scope="module")
def found(made_up: Store) -> dict[str, Any]:
    return choose.shared_likes(made_up)


def test_the_shared_likes_with_the_highest_ndcg_are_chosen(found: dict[str, Any]) -> None:
    tried = found["tried"]
    assert found["comparison"]["choice"] == choose.SHARED
    assert [(each["setting"], each["value"]) for each in tried] == [
        (name, value) for name, values in CHOICES.items() for value in values
    ]
    for name, values in CHOICES.items():
        step = [each for each in tried if each["setting"] == name]
        assert max(step, key=lambda each: each["ndcg"])["chosen"]
        assert sum(each["chosen"] for each in step) == 1
        assert found["chosen"][name] == next(each["value"] for each in step if each["chosen"])
        assert found["chosen"][name] in values
    measured = found["comparison"]["readers"]["all"]["methods"][choose.SHARED]["ndcg"]["value"]
    assert measured == pytest.approx(tried[-3:][[each["chosen"] for each in tried[-3:]].index(True)]["ndcg"])


def test_a_longer_memory_knows_more_readers(found: dict[str, Any]) -> None:
    longer = found["longer_memory"]
    shares = list(longer["cases_with_an_earlier_like"].values())
    assert 0 < shares[0] <= shares[1] <= shares[2] <= 1
    measured = longer["comparison"]["readers"]["all"]["methods"]
    assert list(measured) == ["popular", "24 hours", "48 hours", "72 hours"]
    assert measured["24 hours"]["ndcg"] != measured["72 hours"]["ndcg"]


def test_hours_must_be_there(made_up: Store) -> None:
    with (
        pytest.raises(HourUnavailable, match="24 hours from"),
        choose.loaded(made_up, HISTORY_DAY - DAY, HISTORY_DAY),
    ):
        pass


def test_the_command_writes_what_it_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(cli.DATA_VARIABLE, raising=False)
    monkeypatch.setattr(choose, "shared_likes", lambda store: {"chosen": asdict(Settings())})
    assert cli.main(["--data-dir", str(tmp_path / "data"), "shared-likes"]) == 0
    assert json.loads(capsys.readouterr().out)["chosen"]["width"] == 2
    monkeypatch.undo()
    monkeypatch.delenv(cli.DATA_VARIABLE, raising=False)
    assert cli.main(["--data-dir", str(tmp_path / "data"), "shared-likes"]) == 1
    assert "have not been collected" in capsys.readouterr().err
    assert cli.main(["shared-likes"]) == 1, "no folder was named"
