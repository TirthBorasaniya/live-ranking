"""Random days on a small network, with everything that can happen to posts, likes and accounts."""

import random
from dataclasses import replace
from typing import Any

from live_ranking.events import LIKE, REPOST, Event, to_us
from tests.helpers import START, account, delete, number, post, reaction, tid

HOUR_US = 3_600_000_000
# The day before the history day, the history day, and the day of the cases.
FIRST_DAY = START.replace(hour=0)
PEOPLE = [f"did:p{number:02}" for number in range(12)]
_LANGUAGES: list[list[str]] = [["en"], ["en", "de"], ["pt-BR"], ["pt"], ["ja"], []]


def made_up_days(seed: int, *, days: int = 3, events: int = 900) -> list[Event]:
    """Draw events in order. No account writes while it is inactive, and only existing records are deleted."""
    draw = random.Random(seed)
    found: list[Event] = []
    written: list[tuple[str, str]] = []
    on_the_way: list[tuple[str, str, dict[str, Any]]] = []
    likes: list[tuple[str, str, tuple[str, str]]] = []
    away: set[str] = set()
    now = to_us(FIRST_DAY)

    def add(make: Any, *args: Any, **extra: Any) -> None:
        found.append(make(len(found) + 1, now, *args, **extra))

    while True:
        now += 1 + int(draw.expovariate(events / (days * 24 * HOUR_US)))
        if now >= to_us(FIRST_DAY) + days * 24 * HOUR_US:
            return found
        did, action = draw.choice(PEOPLE), draw.random()
        if did in away:
            away.discard(did)
            add(account, did, None, active=True)
            now += 1
        if on_the_way and draw.random() < 0.05:
            # The likes of a post may arrive before the post.
            author, key, content = on_the_way.pop(0)
            if author not in away:
                add(post, author, key, "text", **content)
                now += 1
        if action < 0.12 or not written:
            extra: dict[str, Any] = {"langs": draw.choice(_LANGUAGES)}
            if draw.random() < 0.15:
                extra["reply"] = {"parent": {"uri": "at://x"}, "root": {"uri": "at://x"}}
            if draw.random() < 0.15:
                extra["labels"] = {"values": [{"val": draw.choice(["porn", "bot"])}]}
            written.append((did, tid(now)))
            if draw.random() < 0.1:
                # The archive has only the last version of a post that was edited.
                extra["kind"] = "update"
            if draw.random() < 0.2:
                on_the_way.append((did, tid(now), extra))
            else:
                add(post, did, tid(now), "text", **extra)
        elif action < 0.9:
            # Recent posts get most of the likes, and some posts get many.
            target = written[-1 - min(int(draw.expovariate(0.2)), len(written) - 1)]
            likes.append((did, tid(now), target))
            add(reaction, did, tid(now), target)
        elif action < 0.91:
            # A resync sends a post again, or its author edits it.
            did, key = written[-1 - draw.randrange(min(20, len(written)))]
            if did not in away:
                kind = draw.choice(["create", "update"])
                add(post, did, key, "text", kind=kind, langs=draw.choice(_LANGUAGES))
        elif action < 0.94 and likes:
            # A resync sends a like again, or an app sends a second one for the same post.
            did, key, target = draw.choice(likes[-20:])
            if did not in away:
                again = key if draw.random() < 0.5 else tid(now)
                likes.append((did, again, target))
                add(reaction, did, again, target)
        elif action < 0.97 and likes:
            did, key, _ = likes.pop(-1 - draw.randrange(min(20, len(likes))))
            if did not in away:
                likes = [like for like in likes if like[:2] != (did, key)]
                add(delete, did, key, LIKE)
        elif action < 0.99:
            did, key = written.pop(-1 - draw.randrange(min(10, len(written))))
            if did not in away:
                add(delete, did, key)
        else:
            away.add(did)
            add(account, did, draw.choice(["deleted", "takendown", "deactivated", "suspended"]))


def with_reposts(events: list[Event]) -> list[Event]:
    """Let readers also repost about a third of the posts that they like, until they undo that like."""
    found: list[Event] = []
    for event in events:
        found.append(event)
        if event.collection == LIKE and event.rkey and number(event.rkey) % 3 == 0:
            found.append(replace(event, collection=REPOST))
    return [replace(event, seq=place) for place, event in enumerate(found, start=1)]
