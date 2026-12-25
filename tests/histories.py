"""Random histories that could happen: only existing records are deleted, edited or sent again."""

from typing import Any

from hypothesis import strategies as st

from live_ranking.events import LIKE, POST, Event, to_us
from tests.helpers import START, account, delete, post, reaction, tid

HOUR_US = 3_600_000_000
ACTIONS = ["create", "create", "create", "delete", "edit", "recreate", "resync", "status", "status", "wait"]
STATUSES = [
    ("deleted", False),
    ("takendown", False),
    ("deactivated", False),
    ("suspended", False),
    (None, True),
]


@st.composite
def histories(draw: Any, *, max_steps: int = 30, max_hours: int = 80) -> list[Event]:
    """Draw events in order, with strictly rising times inside ``max_hours`` hours from START."""
    events: list[Event] = []
    keys: dict[str, list[tuple[str, str]]] = {did: [] for did in ("did:a", "did:b", "did:c")}
    inactive: set[str] = set()
    gone: dict[str, list[tuple[str, str]]] = {did: [] for did in keys}
    now, end = to_us(START), to_us(START) + max_hours * HOUR_US - 1_000

    def add(make: Any, *args: Any, **extra: Any) -> None:
        nonlocal now
        now += 1
        events.append(make(len(events) + 1, now, *args, **extra))

    def send(did: str, collection: str, rkey: str) -> None:
        if collection == POST:
            add(post, did, rkey, f"text {len(events)}")
        else:
            add(reaction, did, rkey, ("did:z", "subject"))

    for _ in range(draw(st.integers(1, max_steps))):
        now = min(
            end - 100,
            now + draw(st.sampled_from([0, 0, 1, 7, 23, 26])) * HOUR_US + draw(st.integers(0, HOUR_US)),
        )
        if now >= end - 100:
            break
        did, action = draw(st.sampled_from(sorted(keys))), draw(st.sampled_from(ACTIONS))
        known = keys[did]
        if did in inactive and action != "status":
            # An account cannot write until it is active again.
            inactive.discard(did)
            add(account, did, None, active=True)
        chosen = draw(st.sampled_from(sorted(known))) if known else None

        if action == "create":
            collection = draw(st.sampled_from([POST, POST, LIKE]))
            known.append((collection, tid(now)))
            send(did, collection, tid(now))
        elif action == "status":
            status, active = draw(st.sampled_from(STATUSES))
            (inactive.discard if active else inactive.add)(did)
            if status in ("deleted", "takendown"):
                gone[did] += known
                known.clear()
            add(account, did, status, active=active)
        elif action == "resync":
            add(Event, did, "sync")
            # The records may follow some time later, and an account that came back brings its old ones.
            now = min(end - 100, now + draw(st.sampled_from([0, 0, 1, 2])) * HOUR_US)
            known += gone.pop(did, [])
            gone[did] = []
            for collection, rkey in list(known):
                if draw(st.booleans()):
                    send(did, collection, rkey)
                else:
                    known.remove((collection, rkey))
        elif chosen and action == "delete":
            known.remove(chosen)
            add(delete, did, chosen[1], chosen[0])
        elif chosen and action == "recreate":
            add(delete, did, chosen[1], chosen[0])
            send(did, *chosen)
        elif chosen and action == "edit" and chosen[0] == POST:
            add(post, did, chosen[1], f"edit {len(events)}", kind="update")
    return events
