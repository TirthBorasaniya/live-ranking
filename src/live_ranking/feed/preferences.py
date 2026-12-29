"""Which of both lists do readers like more, the one that is made for them or the popular one?

Only visits count in which the lists took turns. A reader favours the list that brought more of the posts that
this reader liked there. Every reader counts once, however many likes there are, because the likes of one
person depend on each other.
"""

from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from math import sqrt
from typing import Any, Final

import orjson

from live_ranking.feed.history import FOLDER
from live_ranking.feed.visits import OWN, POPULAR, Visit
from live_ranking.objects import Objects

# With fewer readers who favour a list, there is no answer yet. This many usually notice it if 60% of all
# readers favour the same list. For 55%, it takes 800.
ENOUGH: Final = 200
# For intervals that hold the true share in 95% of all cases.
_WIDTH: Final = 1.96
_AT_ONCE: Final = 16


def compare(objects: Objects) -> dict[str, Any]:
    """Add up all mixed visits in the reading history. The result has totals only."""
    visits, readers, favour = 0, 0, Counter[str]()
    seen, liked = Counter[str](), Counter[str]()
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        for code in objects.folders(FOLDER):
            keys = [item.key for item in objects.items(f"{FOLDER}{code}/")]
            mixed, looked, likes = _of_reader(data for data in pool.map(objects.read, keys) if data)
            visits, readers = visits + mixed, readers + bool(mixed)
            seen, liked = seen + looked, liked + likes
            if likes[OWN] != likes[POPULAR]:
                favour[OWN if likes[OWN] > likes[POPULAR] else POPULAR] += 1
    return {
        "readers": readers,
        "mixed_visits": visits,
        "posts_seen": {name: seen[name] for name in (OWN, POPULAR)},
        "likes": {name: liked[name] for name in (OWN, POPULAR)},
        "readers_who_favour": {name: favour[name] for name in (OWN, POPULAR)},
        **answer(favour[OWN], favour[POPULAR]),
    }


def answer(own: int, popular: int) -> dict[str, Any]:
    """Say which list wins, if this many readers favour the one and the other.

    The number of readers has to be fixed before anybody looks. Who looks again and again finds a winner by
    chance some day.
    """
    count = own + popular
    if count < ENOUGH:
        return {"answer": "too early", "readers_missing": ENOUGH - count}
    middle = (own + _WIDTH**2 / 2) / (count + _WIDTH**2)
    half = _WIDTH / (count + _WIDTH**2) * sqrt(own * popular / count + _WIDTH**2 / 4)
    low, high = middle - half, middle + half
    return {
        "answer": OWN if low > 0.5 else POPULAR if high < 0.5 else "open",
        "share_who_favour_personal": {"value": own / count, "low": low, "high": high},
    }


def _of_reader(files: Iterable[bytes]) -> tuple[int, Counter[str], Counter[str]]:
    """Return how many mixed visits a reader had, and how many posts of each list the reader saw and liked."""
    brought_by: dict[str, dict[str, str]] = {}
    visit_of: dict[str, str] = {}
    reactions = set[tuple[str, str, str]]()
    for data in files:
        entry = orjson.loads(data)
        if "turns" in entry:
            visit = Visit.unpacked(data)
            if visit.mixed:
                brought_by[visit.name] = visit.brought_by()
        elif "reactions" in entry:
            reactions |= {(event, uri, request_id) for event, uri, request_id in entry["reactions"]}
        else:
            visit_of[entry["request"]] = entry["list"]
    # An app may report the same thing twice, or a post on two pages.
    happened = {(event, visit_of.get(request_id, ""), uri) for event, uri, request_id in reactions}
    counts = {"seen": Counter[str](), "like": Counter[str]()}
    for event, visit_name, uri in happened:
        name = brought_by.get(visit_name, {}).get(uri)
        if name and event in counts:
            counts[event][name] += 1
    return len(brought_by), counts["seen"], counts["like"]
