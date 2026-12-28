"""The final test of the ranker: what it reads, what it answers, and that it runs only once."""

from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest

from live_ranking.learning import trees
from live_ranking.ranking import chosen, cli, final
from live_ranking.ranking.final import Refused
from live_ranking.ranking.protocol import DAY, LEARNING_DAYS, SETTINGS_DAY, TEST_DAY
from live_ranking.storage.store import Store
from tests.flink import needs_job
from tests.tastes import Tastes, standing_in

NOTHING = cast(Store, None)


@pytest.fixture(scope="module")
def loads() -> list[tuple[datetime, datetime, bool]]:
    return []


@pytest.fixture(scope="module")
def found(
    loads: list[tuple[datetime, datetime, bool]], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    """The final test on five made-up days, with a small ranker."""
    tastes = Tastes.draw(0.8, days=5, readers=200, posts=600, likes=5000)
    with standing_in(tastes, TEST_DAY + DAY, loads) as store, pytest.MonkeyPatch.context() as patch:
        small = trees.Settings((), chosen.RANKER_SETTINGS.numbers, 7, 40)
        patch.setattr(chosen, "RANKER_SETTINGS", small)
        return final.run(store, tmp_path_factory.mktemp("results") / final.RESULT)


@needs_job
def test_only_the_last_step_opens_the_test_day(
    found: dict[str, Any], loads: list[tuple[datetime, datetime, bool]]
) -> None:
    first, second = LEARNING_DAYS
    assert loads == [(first, second + DAY, True), (SETTINGS_DAY, TEST_DAY + DAY, False)]
    assert found["day"] == "2026-12-11"


@needs_job
def test_the_ranker_is_compared_with_the_simple_methods(found: dict[str, Any]) -> None:
    order = found["order"]
    for group in ("all", "many likes"):
        methods = order["readers"][group]["methods"]
        assert list(methods) == ["popular", "known authors", "people who liked the same posts", "ranker"]
    assert order["readers"]["all"]["cases"] == order["cases"]["cases"] > 100
    ranker = order["readers"]["all"]["methods"]["ranker"]
    question = found["questions"][0]
    assert question["more_ndcg"] == ranker["more_ndcg_than"]["people who liked the same posts"]
    assert "beat people who liked the same posts" in question["question"]
    ages = [each for each in order["by_age_of_the_liked_post"].values() if each["right_answers"]]
    assert sum(each["right_answers"] for each in ages) == order["cases"]["likes_in_the_hour"]["right answer"]
    for each in ages:
        assert list(each["share_among_the_first_30"]) == ["people who liked the same posts", "ranker"]
    assert 0 < order["right_answers_among_the_candidates"] <= 1


@needs_job
def test_the_hourly_ranker_is_the_one_that_is_compared_with_the_simple_methods(found: dict[str, Any]) -> None:
    """All readers take part in both comparisons here, so both have to find the same."""
    fresh, order = (found[part]["readers"]["all"]["methods"] for part in ("freshness", "order"))
    assert list(fresh) == ["hourly", "fresh counters", "everything fresh"]
    for measure in ("ndcg", "recall"):
        assert fresh["hourly"][measure] == order["ranker"][measure]
    question = found["questions"][1]
    assert question["more_ndcg"] == fresh["everything fresh"]["more_ndcg_than"]["hourly"]
    assert question["more_ndcg"] != fresh["fresh counters"]["more_ndcg_than"]["hourly"]
    assert found["freshness"]["events_too_late_for_the_job"] == 0
    assert found["freshness"]["values_of_the_job_compared_with_sql"] > 100


@pytest.mark.parametrize(
    ("low", "high", "answer"), [(0.01, 0.2, "yes"), (-0.01, 0.2, "open"), (-0.2, -0.01, "no, less")]
)
def test_an_answer_needs_an_interval_without_zero(low: float, high: float, answer: str) -> None:
    more = {"value": (low + high) / 2, "low": low, "high": high}
    measured = {"readers": {"all": {"methods": {"new": {"more_ndcg_than": {"old": more}}}}}}
    assert final._answer("is it better?", measured, "new", "old") == {
        "question": "is it better?", "more_ndcg": more, "answer": answer,
    }  # fmt: skip


def test_the_test_day_is_opened_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def report(_store: Store, _day: datetime) -> NoReturn:
        raise AssertionError("the test day was opened")

    monkeypatch.setattr(final, "_report", report)
    for wrong in (None, tmp_path / "other.json"):
        with pytest.raises(Refused, match=r"only for a report in results/ranker-test\.json"):
            final.run(NOTHING, wrong)
    (tmp_path / final.RESULT).write_text("{}")
    with pytest.raises(Refused, match="has been opened before"):
        final.run(NOTHING, tmp_path / final.RESULT)


def test_a_rehearsal_takes_the_settings_day(monkeypatch: pytest.MonkeyPatch) -> None:
    days: list[datetime] = []
    monkeypatch.setattr(final, "_report", lambda _, day: days.append(day))
    final.rehearse(NOTHING)
    assert days == [SETTINGS_DAY]


def test_the_command_needs_a_file_for_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--data-dir", str(tmp_path / "data"), "test"]) == 1
    assert "the test day is opened only for a report" in capsys.readouterr().err
