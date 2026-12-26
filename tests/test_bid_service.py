"""The bid service: the same facts as in SQL, the same purchases as in the replay, and its speed."""

import json
import math
import os
from pathlib import Path
from typing import Any

import orjson
import pytest

from ad_bidding import bidding, clicks, dataset, protocol, speed
from ad_bidding.bidder import Bidder
from ad_bidding.bids import Strategy
from ad_bidding.compare import MEASURED_DAYS
from ad_bidding.dataset import AHEAD_US, open_training
from ad_bidding.replay import replay
from ad_bidding.service import BID, CLICKED, WON, BidService, facts
from live_ranking.learning.logistic import Logistic
from live_ranking.serving import load
from live_ranking.serving.web import Request
from tests.ad_logs import ad, needs_real_logs, store_training_days, write_log

JUNE = MEASURED_DAYS[0]
FIELDS = ", ".join(speed._FIELDS)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return store_training_days(tmp_path)


def ask(service: BidService, path: str, **values: Any) -> Any:
    answer = service.handle(Request("POST", path, body=orjson.dumps(values)))
    assert answer.status in (200, 204)
    return json.loads(answer.body) if answer.body else None


@pytest.mark.parametrize("name", bidding.STRATEGIES)
def test_the_service_buys_what_the_replay_buys(folder: Path, name: str) -> None:
    """Requests, prices and clicks of all campaigns arrive in the order of the log."""
    with open_training(folder) as con:
        clicks.prepare(con, [JUNE])
        model, past = bidding.learn(con, JUNE.first)
        campaigns = bidding.campaigns(con, JUNE)
        ads = con.sql(f"""SELECT {FIELDS}, price, clicked FROM ads WHERE {JUNE.rows}
            ORDER BY time_us, bid_id""").to_arrow_table().to_pylist()  # fmt: skip
        in_time = {
            bid_id
            for (bid_id,) in con.execute(
                f"SELECT bid_id FROM ads WHERE clicked AND click_us <= time_us + {clicks.OUTCOME_AFTER_US}"
            ).fetchall()
        }
    ways = {
        each: bidding.strategies(past[each], 1 / 2, protocol.PACE, protocol.PRICE_EVIDENCE)[name]
        for each in JUNE.campaigns
    }
    service = BidService(
        Logistic.from_json(model.to_json()),
        {each: Bidder(ways[each], protocol.LEVEL, past[each].cost / 2, AHEAD_US) for each in ways},
    )
    bought: dict[str, list[bool]] = {each: [] for each in JUNE.campaigns}
    for request in ads:
        price, clicked = request.pop("price"), request.pop("clicked")
        answer = ask(service, BID, **request)
        won = answer["bid"] > price
        bought[request["campaign"]].append(won)
        if won:
            ask(service, WON, price=price, time_us=request["time_us"], **answer["notice"])
            if clicked and request["id"] in in_time:
                ask(service, CLICKED, **answer["notice"])
    for each in campaigns:
        results = replay(each.days, each.past.cost / 2, ways[each.name], protocol.LEVEL)
        expected = [bool(won) for result in results for won in result.ads]
        assert 0 < sum(expected) < len(expected)
        assert bought[each.name] == expected


def test_requests_that_overtake_each_other_do_no_harm() -> None:
    bidder = Bidder(Strategy(1000), protocol.LEVEL, 100, AHEAD_US)
    hour = 3_600_000_000
    assert bidder.bid(10 * hour, 0.0) == 100
    bidder.won(9 * hour, "a", 0.0, 60)
    assert bidder.bid(8 * hour, 0.0) == 40, "it is still the same day"
    bidder.won(15 * hour, "b", 0.0, 30)
    bidder.won(14 * hour, "c", 0.0, 5)
    assert bidder.bid(40 * hour, 0.0) == 100, "the budget starts anew"


def test_a_wrong_request_is_refused(folder: Path) -> None:
    service = BidService(Logistic(0.0, {}, {}), {"1458": Bidder(Strategy(1), protocol.LEVEL, 1, 0)})
    for path, body, status in (
        (BID, b"no json", 400),
        (BID, b"[]", 400),
        (BID, b'{"campaign": "1458"}', 400),
        (BID, b'{"campaign": "9999"}', 400),
        ("/other", b'{"campaign": "1458"}', 404),
    ):
        assert service.handle(Request("POST", path, body=body)).status == status


def test_the_model_is_told_the_same_live_as_from_the_logs(tmp_path: Path) -> None:
    agents = (
        "Mozilla/5.0 (Windows NT 6.1; WOW64) AppleWebKit/535.7 (KHTML, like Gecko) Chrome/16.0 360EE",
        "Mozilla/4.0 (compatible; MSIE 7.0; Windows NT 5.1; Trident/4.0; QQBrowser/7.3)",
        "MOZILLA/5.0 (IPHONE; CPU IPHONE OS 6_1 LIKE MAC OS X) SAFARI/8536.25",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_8) Safari/536.26",
        "Mozilla/5.0 (compatible; MSIE 10.0; Windows NT 6.2; Trident/6.0)",
        "Mozilla/5.0 (X11; Linux x86_64) Firefox/21.0",
        "something else",
        "null",
    )
    fields = {"site": "null", "slot": "slot-2", "visibility": "OtherView", "floor_price": 19, "width": 160}
    ads = [
        ad(
            f"ad-{n}",
            f"201306060000{n:02}000",
            user_agent=agent,
            **(fields if n % 2 else {"exchange": "null"}),
        )
        for n, agent in enumerate(agents)
    ]
    log = "training2nd/imp.20130606.txt.bz2"
    write_log(tmp_path / log, ads)
    dataset.store(tmp_path, tmp_path / "ads", [log])
    raw, told = facts_of(tmp_path / "ads", "ads")
    assert [facts(each) for each in raw] == told
    assert [(each["system"], each["browser"]) for each in told] == [
        ("windows 7", "360"),
        ("windows xp", "tencent"),
        ("ios", "safari"),
        ("mac", "safari"),
        ("windows 8", "ie"),
        ("linux", "firefox"),
        ("other", "other"),
        (None, None),
    ]


@needs_real_logs
def test_the_model_is_told_the_same_about_real_ads() -> None:
    """One ad for every twentieth user agent of the training days."""
    raw, told = facts_of(
        Path(os.environ["AD_BIDDING_DATA"]) / "ads",
        """(SELECT * FROM ads WHERE hash(user_agent) % 20 = 0
        QUALIFY row_number() OVER (PARTITION BY user_agent ORDER BY time_us, bid_id) = 1)""",
    )
    assert len(raw) > 5000
    assert [facts(each) for each in raw] == told


def facts_of(folder: Path, ads: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return raw ads, and what the click model learns about them from the logs."""
    named = ", ".join(f"{sql} AS {name}" for name, sql in clicks.FACTS.items())
    with open_training(folder) as con:
        clicks.name_agents(con)
        joined = f"FROM {ads} LEFT JOIN agents USING (user_agent) ORDER BY time_us, bid_id"
        raw, told = (con.sql(f"SELECT {what} {joined}").to_arrow_table() for what in (FIELDS, named))
    return raw.to_pylist(), told.to_pylist()


def test_the_speed_is_measured_under_load(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load, "LATE_S", math.inf)
    monkeypatch.setattr(speed, "RATE", 900)
    monkeypatch.setattr(speed, "SECONDS", 1)
    monkeypatch.setattr(speed, "STEP_SECONDS", 1)
    monkeypatch.setattr(speed, "GOAL_MS", 10_000)
    found = speed.run(folder)
    assert [each["per_second"] for each in found["rates"]] == [900, 1800]
    assert found["highest_rate_within_goal"] == 1800
    assert found["search_ended_because"] == "there were no more ads"
    assert [each["requests"] for each in found["rates"]] == [900, 1800]
    assert found["without_the_network"]["requests"] == 5 * 3 * 120
    for each in found["rates"]:
        assert 0 < each["median_ms"] <= each["p99_ms"] <= each["p99_9_ms"] <= each["longest_ms"]
        assert 0 < each["clicked"] < each["won"] < each["requests"]


def test_the_search_ends_at_the_first_rate_that_is_too_slow(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(load, "LATE_S", math.inf)
    monkeypatch.setattr(speed, "SECONDS", 1)
    monkeypatch.setattr(speed, "GOAL_MS", 0)
    found = speed.run(folder)
    assert ([each["per_second"] for each in found["rates"]], found["highest_rate_within_goal"]) == ([1000], 0)
    assert found["search_ended_because"] == "the service missed the goal"


def test_a_busy_machine_gives_no_result(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def held(port: int, log: Any, rate: int, seconds: float) -> dict[str, Any]:
        if rate > most:
            raise load.Disturbed("made up")
        return {"per_second": rate, "p99_ms": 1.0}

    monkeypatch.setattr(speed, "_hold", held)
    monkeypatch.setattr(speed, "RATE", 400)
    monkeypatch.setattr(speed, "SECONDS", 1)
    monkeypatch.setattr(speed, "STEP_SECONDS", 1)
    most = 100
    with pytest.raises(load.Disturbed):
        speed.run(folder)
    most = 900
    found = speed.run(folder)
    assert found["highest_rate_within_goal"] == 800
    assert found["search_ended_because"] == "one sender cannot send 1200 requests per second"
