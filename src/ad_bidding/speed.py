"""Measures how long a bid takes, from the raw request to the answer.

The bid service runs in a process of its own. This process plays the ad exchange. It sends the requests of a
logged day at a given rate, much faster than they came, and tells the service which of its bids won, for which
price, and which ads were clicked.
"""

import asyncio
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

import numpy as np
import orjson

from ad_bidding import bidding, clicks, protocol
from ad_bidding.bidder import Bidder
from ad_bidding.bids import Strategy
from ad_bidding.compare import MEASURED_DAYS
from ad_bidding.dataset import AHEAD_US, open_training
from ad_bidding.service import BID, CLICKED, WON, BidService
from live_ranking.learning.facts import Floats
from live_ranking.learning.logistic import Logistic
from live_ranking.serving.load import Disturbed, Times, message, send, undisturbed
from live_ranking.serving.server import in_own_process
from live_ranking.serving.web import Handler, Request

GOAL_MS: Final = 5.0
# Requests per second, and for how long. Higher rates follow until one misses the goal.
RATE: Final = 1000
SECONDS: Final = 60
STEP_SECONDS: Final = 10
_ADS: Final = 200_000
_FIELDS: Final = (
    "bid_id AS id", "time_us", "campaign", "exchange", "site", "slot", "width", "height", "visibility",
    "format", "floor_price", "user_agent",
)  # fmt: skip


def run(folder: Path) -> dict[str, Any]:
    period = MEASURED_DAYS[0]
    with open_training(folder) as con:
        clicks.prepare(con, [period])
        model, past = bidding.learn(con, period.first)
        rows = con.sql(f"""SELECT {", ".join(_FIELDS)}, price, clicked
            FROM ads WHERE {period.rows} ORDER BY time_us, bid_id LIMIT {_ADS}""")
        ads = rows.to_arrow_table().to_pylist()
    ways = {name: _strategy(past[name]) for name in period.campaigns}
    log = Log(ads)
    alone = _alone(build(model.to_json(), ways), log.requests)
    rates: list[dict[str, Any]] = []
    end = "the service missed the goal"
    while not rates or rates[-1]["p99_ms"] <= GOAL_MS:
        rate, seconds = RATE * (len(rates) + 1), STEP_SECONDS if rates else SECONDS
        if rate * seconds > len(ads):
            end = "there were no more ads"
            break
        try:
            with in_own_process(build, model.to_json(), ways) as port:
                rates.append(asyncio.run(_hold(port, log, rate, seconds)))
        except Disturbed:
            if not rates:
                raise
            end = f"one sender cannot send {rate} requests per second"
            break
    held = [each["per_second"] for each in rates if each["p99_ms"] <= GOAL_MS]
    return {
        "without_the_network": alone,
        "rates": rates,
        "highest_rate_within_goal": max(held, default=0),
        "search_ended_because": end,
    }


def build(model: str, ways: dict[str, tuple[Strategy, float]]) -> Handler:
    bidders = {name: Bidder(way, protocol.LEVEL, budget, AHEAD_US) for name, (way, budget) in ways.items()}
    return BidService(Logistic.from_json(model), bidders).handle


def _strategy(past: bidding.Past) -> tuple[Strategy, float]:
    share = bidding.BUDGETS[bidding.MAIN_BUDGET]
    ways = bidding.strategies(past, share, protocol.PACE, protocol.PRICE_EVIDENCE)
    return ways[protocol.STRATEGY], share * past.cost


class Log:
    """The requests of a day, and how their auctions ended."""

    def __init__(self, ads: Sequence[dict[str, Any]]) -> None:
        self._ads = ads
        self.requests = [
            orjson.dumps({k: v for k, v in ad.items() if k not in ("price", "clicked")}) for ad in ads
        ]
        self.won = self.clicked = 0

    def follow(self, number: int, status: int, body: bytes) -> list[bytes]:
        """Return the notices that an exchange would send after this answer."""
        if status != 200:
            raise RuntimeError(f"the service answered with {status}")
        answer, ad = orjson.loads(body), self._ads[number]
        if answer["bid"] <= ad["price"]:
            return []
        self.won += 1
        notice = answer["notice"] | {"price": ad["price"], "time_us": ad["time_us"]}
        notices = [message(WON, orjson.dumps(notice))]
        if ad["clicked"]:
            self.clicked += 1
            notices.append(message(CLICKED, orjson.dumps(answer["notice"])))
        return notices


def _alone(handler: Handler, bodies: Sequence[bytes]) -> dict[str, float]:
    """Time the service without a server or a network."""
    took = np.empty(len(bodies))
    with undisturbed():
        for number, body in enumerate(bodies):
            start = time.perf_counter()
            handler(Request("POST", BID, body=body))
            took[number] = time.perf_counter() - start
    return {"requests": len(bodies)} | _spread(took)


async def _hold(port: int, log: Log, rate: int, seconds: int) -> dict[str, Any]:
    log.won = log.clicked = 0
    requests = [message(BID, body) for body in log.requests[: rate * seconds]]
    times: Times = await send(port, requests, rate, log.follow)
    return {
        "per_second": rate,
        "requests": len(requests),
        "answered_per_second": len(requests) / times.lasted,
        **_spread(times.answered),
        "sent_late_p99_ms": float(np.quantile(times.ready, 0.99) * 1000),
        "won": log.won,
        "clicked": log.clicked,
    }


def _spread(seconds: Floats) -> dict[str, float]:
    median, p99, p999 = np.quantile(seconds, [0.5, 0.99, 0.999]) * 1000
    return {
        "median_ms": float(median),
        "p99_ms": float(p99),
        "p99_9_ms": float(p999),
        "longest_ms": float(seconds.max() * 1000),
    }
