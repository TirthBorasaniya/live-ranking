"""The delete rules written as a plain replay, one event at a time, to compare the query with."""

from dataclasses import dataclass, field

from live_ranking.events import COLLECTIONS, Event, tid_time_us
from live_ranking.rows import OLD_AFTER_US

SETTLES_US = 24 * 3_600_000_000


@dataclass
class Record:
    first_seen: int
    last_seen: int
    text: str
    edited_at: int | None = None


@dataclass
class Model:
    records: dict[tuple[str, str, str], Record] = field(default_factory=dict)
    syncs: dict[str, list[int]] = field(default_factory=dict)
    inactive: set[str] = field(default_factory=set)

    def apply(self, event: Event) -> None:
        now = event.seen_us
        if event.kind == "sync":
            self.syncs.setdefault(event.did, []).append(now)
        elif event.kind == "account":
            (self.inactive.discard if event.active else self.inactive.add)(event.did)
            if event.status in ("deleted", "takendown"):
                self.records = {key: record for key, record in self.records.items() if key[1] != event.did}
        else:
            key = (COLLECTIONS[event.collection], event.did, event.rkey)
            known = self.records.get(key)
            old = (tid_time_us(event.rkey) or now) < now - OLD_AFTER_US
            text = str((event.record or {}).get("text", ""))
            if event.kind == "delete":
                self.records.pop(key, None)
            elif event.kind == "update":
                if old:
                    self.records.pop(key, None)
                elif known:
                    known.text, known.edited_at, known.last_seen = text, now, now
            elif known:
                known.last_seen = now
            elif not old:
                self.records[key] = Record(now, now, text)

    def live(
        self, kind: str, through_us: int, *, hide_inactive: bool
    ) -> dict[tuple[str, str], tuple[int, str, int | None]]:
        """Return what still counts: records not deleted, and sent again by every settled resync."""
        found = {}
        for (collection, did, rkey), record in self.records.items():
            settled = [at for at in self.syncs.get(did, []) if at < through_us - SETTLES_US]
            lost = any(record.first_seen < at and record.last_seen <= at for at in settled)
            if collection == kind and not lost and not (hide_inactive and did in self.inactive):
                found[did, rkey] = (record.first_seen, record.text, record.edited_at)
        return found

    def live_edits(
        self, through_us: int, *, hide_inactive: bool
    ) -> dict[tuple[str, str], tuple[int, str, None]]:
        """Return the newest version of every live post that was edited, as post_edits should hold it."""
        posts = self.live("post", through_us, hide_inactive=hide_inactive)
        return {key: (edited_at, text, None) for key, (_, text, edited_at) in posts.items() if edited_at}
