"""Answers the requests of an ad exchange: what to bid, which ads were won, and which were clicked.

A bid request has the fields of the logs. The answer holds the bid and a notice, which the exchange sends back
with the price if the bid wins. The notice carries what the bid was based on, so nothing has to be remembered
about bids that lose. Bids whose auctions are open at the same moment do not know of each other: together they
can exceed the end of a budget by a few ads.
"""

import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, Final

import orjson

from ad_bidding.bidder import Bidder
from ad_bidding.clicks import BROWSERS, SYSTEMS
from live_ranking.learning.logistic import Logistic
from live_ranking.serving.web import Request, Response

BID: Final = "/bid"
WON: Final = "/won"
CLICKED: Final = "/clicked"


class BidService:
    """Bids for several campaigns with one click model. A request names its campaign, as the logs do."""

    def __init__(self, model: Logistic, bidders: Mapping[str, Bidder]) -> None:
        self._model, self._bidders = model, bidders

    def handle(self, request: Request) -> Response:
        try:
            asked = orjson.loads(request.body)
            bidder = self._bidders[asked["campaign"]]
            if request.path == BID:
                log_odds = self._model.score(facts(asked))
                notice = {"campaign": asked["campaign"], "id": asked["id"], "log_odds": log_odds}
                answer = {"bid": bidder.bid(asked["time_us"], log_odds), "notice": notice}
                return Response(200, orjson.dumps(answer), {"content-type": "application/json"})
            if request.path == WON:
                bidder.won(asked["time_us"], asked["id"], asked["log_odds"], asked["price"])
                return Response(204)
            if request.path == CLICKED:
                bidder.clicked(asked["id"])
                return Response(204)
        except (orjson.JSONDecodeError, KeyError, TypeError):
            return Response(400)
        return Response(404)


def facts(request: Mapping[str, Any]) -> dict[str, str | None]:
    """Return what the click model knows about an ad. ``clicks.FACTS`` is the same in SQL."""
    system, browser = _named(request["user_agent"])
    return {
        "campaign": request["campaign"],
        "exchange": request["exchange"],
        "size": f"{request['width']}x{request['height']}",
        "visibility": request["visibility"],
        "format": request["format"],
        "site": request["site"],
        "slot": request["slot"],
        "system": system,
        "browser": browser,
        "floor": str(request["floor_price"] // 10),
    }


@lru_cache(maxsize=10_000)
def _named(user_agent: str | None) -> tuple[str | None, str | None]:
    """Return the system and the browser. Many viewers have the same user agent."""
    if user_agent is None:
        return None, None
    return _first(_SYSTEMS, user_agent), _first(_BROWSERS, user_agent)


def _first(patterns: Mapping[str, re.Pattern[str]], user_agent: str) -> str:
    return next((name for name, pattern in patterns.items() if pattern.search(user_agent)), "other")


_SYSTEMS: Final = {name: re.compile(pattern, re.IGNORECASE) for name, pattern in SYSTEMS.items()}
_BROWSERS: Final = {name: re.compile(pattern, re.IGNORECASE) for name, pattern in BROWSERS.items()}
