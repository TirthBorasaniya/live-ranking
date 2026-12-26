"""The final test on made-up test files: what it learns from which days, and when it opens the test days."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from ad_bidding import bidding, cli, clicks, dataset, final
from ad_bidding.bidding import STRATEGIES, Campaign, Past
from ad_bidding.compare import KINDS, MEASURED_DAYS
from ad_bidding.dataset import CAMPAIGNS, DataProblem, open_test
from ad_bidding.final import PUBLISHED_CLICKS, TEST_DAYS, Refused
from ad_bidding.replay import Day
from live_ranking.learning.facts import Floats
from tests.ad_logs import TEST_FILES, ad, store_test_days, store_training_days, write_log

FIXED, LINEAR, PACED, _ = STRATEGIES


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Training days with 120 ads per campaign. A test day is published to have about 60 of them."""
    for facts in CAMPAIGNS.values():
        first, last = (date.fromisoformat(day) for day in facts["test"])
        monkeypatch.setitem(facts["published"]["test"], "ads", 60 * ((last - first).days + 1) + 1)
    return store_training_days(tmp_path)


@pytest.fixture
def learned(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The slots, one for each day, that every model learned from. Only the two simplest models take part."""
    seen: list[set[str]] = []

    def watched(learn: Callable[..., Any]) -> Callable[..., Any]:
        def spy(table: pa.Table, happened: Floats, weight: Floats, settings: Any) -> Any:
            seen.append(set(table["slot"].to_pylist()))
            return learn(table, happened, weight, settings)

        return spy

    monkeypatch.setattr(final, "KINDS", [replace(kind, learn=watched(kind.learn)) for kind in KINDS[:2]])
    return seen


def training_slots(until: date) -> set[str]:
    """Return the slots of all training days before a day."""
    days = {
        date.fromordinal(day)
        for facts in CAMPAIGNS.values()
        for day in range(
            *(date.fromisoformat(end).toordinal() + n for n, end in enumerate(facts["training"]))
        )
    }
    return {f"slot-{day:%Y%m%d}" for day in days if day < until}


def test_the_test_days_are_those_of_the_protocol() -> None:
    assert sorted(name for period in TEST_DAYS for name in period.campaigns) == sorted(CAMPAIGNS)
    for period in TEST_DAYS:
        for name in period.campaigns:
            assert [period.first.isoformat(), period.last.isoformat()] == CAMPAIGNS[name]["test"]
            assert (period.name == "June") == (CAMPAIGNS[name]["season"] == 2)
    assert {
        budget: sum(each[m] for m in ("June", "October")) for budget, each in PUBLISHED_CLICKS.items()
    } == {budget: each["all"] for budget, each in PUBLISHED_CLICKS.items()}


def test_the_test_learns_only_from_training_days(
    folder: Path, learned: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    clicked, campaigns, bid = store_test_days(folder.parent), [], bidding.bid

    def watched(campaign: Campaign, *settings: Any) -> list[bidding.Result]:
        campaigns.append(campaign)
        return bid(campaign, *settings)

    monkeypatch.setattr(bidding, "bid", watched)
    found = final.run(folder, folder / "ad-test.json")
    for one in campaigns:
        assert one.past.requests * one.volume == pytest.approx(final.per_day(one.name))
        assert one.money("1/8") == pytest.approx(one.past.cost * one.volume / 8)
        assert all(day.in_time.tolist() == day.happened.tolist() for day in one.days)
    assert learned == [training_slots(period.first) for period in TEST_DAYS for _ in range(2)]
    days = {name: [date.fromisoformat(day) for day in facts["test"]] for name, facts in CAMPAIGNS.items()}
    assert found["ads"] == {name: 60 * ((last - first).days + 1) for name, (first, last) in days.items()}
    models = found["click_models"]
    assert models["comparison"]["all"]["clicks"] == clicked
    assert set(models["comparison"]["all"]["models"]) == {"campaign average", "logistic regression"}
    for month in ("June", "October"):
        predicted = models["level"]["predicted_per_click"]["period"][month]["moving"]
        assert models["goal"][month] == {"predicted_per_click": predicted, "met": abs(predicted - 1) <= 0.1}
    for budget, by in found["bids"]["comparison"].items():
        for name in (FIXED, LINEAR, PACED):
            assert 0.2 < by["all"][name]["spent"] < 1, "the budget fits the smaller number of ads"
            low, high = by["all"][name]["between"]["clicks"]
            assert low <= by["all"][name]["clicks"] <= high
        assert found["fixed_bid_by_the_published_rules"][budget]["published"] == PUBLISHED_CLICKS[budget]
    linear, paced = found["bids"]["questions"]
    assert linear["question"] == "does the linear bid buy more clicks than the fixed bid?"
    assert linear["more"] == found["bids"]["comparison"]["1/8"]["all"][LINEAR]["more_than"][FIXED]
    assert paced["question"] == "does the paced bid buy more clicks than the linear bid?"
    assert paced["more"] == found["bids"]["comparison"]["1/8"]["all"][PACED]["more_than"][LINEAR]


def test_browsers_that_only_the_test_days_know_have_a_name(folder: Path) -> None:
    store_test_days(folder.parent)
    with open_test(folder) as con:
        clicks.prepare(con, TEST_DAYS, "offered")
        for period in TEST_DAYS:
            rows = pa.concat_tables(pa.table(part) for part in clicks.measured_rows(con, period, "offered"))
            assert set(rows["system"].to_pylist()) == {"windows 7"}
            assert set(rows["browser"].to_pylist()) == {"firefox"}
            times = rows["time_us"].to_numpy()
            assert (np.diff(times) >= 0).all(), "the ads come in their order"
        assert set(clicks.learning_rows(con, TEST_DAYS[0].first)[0]["browser"].to_pylist()) == {"other"}


def test_the_test_days_are_opened_once_and_only_for_a_report(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def never(*_: Any) -> Any:
        raise AssertionError("the test days were opened")

    monkeypatch.setattr(final, "open_test", never)
    with pytest.raises(Refused, match="only for a report"):
        final.run(folder, None)
    with pytest.raises(Refused, match="only for a report"):
        final.run(folder, folder / "other.json")
    (folder / "ad-test.json").write_text("{}")
    with pytest.raises(Refused, match="opened before"):
        final.run(folder, folder / "ad-test.json")
    assert cli.main(["--data-dir", str(folder.parent), "test"]) == 1
    assert "only for a report" in capsys.readouterr().err


def test_the_rehearsal_never_needs_the_test_files(
    folder: Path, learned: list[set[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert not (folder / "test").exists()
    assert cli.main(["--data-dir", str(folder.parent), "rehearse"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert learned == [training_slots(period.first) for period in MEASURED_DAYS for _ in range(2)]
    for period in MEASURED_DAYS:
        for name in period.campaigns:
            assert found["ads"][name] == pytest.approx(60 * ((period.last - period.first).days + 1), rel=0.35)
    assert "published" not in found["fixed_bid_by_the_published_rules"]["1/8"]


def test_stand_ins_do_not_say_when_an_ad_was_clicked(folder: Path) -> None:
    with dataset.open_training(folder) as con:
        final._stand_in(con)
        assert (
            con.execute("SELECT count(*), count(click_us) FROM offered WHERE clicked").fetchall()[0][1] == 0
        )
        assert con.execute("SELECT count(click_us) > 0 FROM ads WHERE season = 2").fetchall() == [(True,)]


def test_an_ad_from_another_day_stops_the_test(folder: Path) -> None:
    store_test_days(folder.parent)
    with open_test(folder) as con:
        first = con.execute("SELECT min(day) FROM offered WHERE campaign = '2821'").fetchall()
    assert first == [(date(2013, 10, 23),)]
    row = ad("early", "20131022230000000", campaign="2821", clicks=0, conversions=0)
    write_log(folder.parent / TEST_FILES[1], [row], extra=("clicks", "conversions"))
    dataset.store(folder.parent, folder, [TEST_FILES[1]])
    with pytest.raises(DataProblem, match="1 ads of the test files are from other days"):
        open_test(folder)


@pytest.mark.parametrize(
    ("linear", "paced", "answers"),
    [
        (1.5, 1.6, [("yes", True), ("yes", True)]),
        (1.5, 1.5, [("yes", True), ("open", True)]),
        (1.0, 1.5, [("open", True), ("yes", False)]),
        (1.5, 1.2, [("yes", True), ("no, fewer", True)]),
        (0.5, 0.5, [("no, fewer", True), ("open", False)]),
    ],
)
def test_the_second_question_counts_only_after_a_yes(
    monkeypatch: pytest.MonkeyPatch, linear: float, paced: float, answers: list[tuple[str, bool]]
) -> None:
    fixed = np.random.default_rng(1).poisson(20, 1000).astype(np.float64)
    noise = np.random.default_rng(2).normal(0, 0.3, (1000, 2))
    noise -= noise.mean(axis=0)
    counted = np.column_stack([fixed, fixed * linear + noise[:, 0], fixed * paced + noise[:, 1], fixed])
    monkeypatch.setattr(bidding, "clicks_by_people", lambda _: counted)
    assert [(each["answer"], each["counts"]) for each in final._answers([])] == answers


def test_the_published_rules_have_one_budget_for_all_days() -> None:
    """All ads cost 10, and every tenth is clicked. The budget of both days is enough for the first one."""
    count = 200
    clicked = (np.arange(count) % 10 == 0).astype(np.float64)
    price, once = np.full(count, 10.0), np.ones(count)
    past = Past(np.zeros(count, np.int64), price, once / 10, clicked, once)
    days = tuple(Day(n, np.arange(count), price, once, clicked, clicked) for n in (0, 1))
    campaign = Campaign("1458", "June", past, days, (np.zeros(count, np.int64),) * 2)
    found = final._published_rules([campaign])
    assert found == {
        "1/2": {"all": 20, "June": 20},
        "1/8": {"all": 5, "June": 5},
        "1/32": {"all": 2, "June": 2},
    }
