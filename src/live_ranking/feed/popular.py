"""Ranks recent posts by how many people like them now.

Each like counts 1 when it is given and loses half of its weight every HALF_LIFE. The sum can be kept up to
date from one number and the time of its last change, so a streaming job can maintain the same score.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

import duckdb

from live_ranking.storage.current import DUCKDB
from live_ranking.storage.store import HOUR, Store

ALGORITHM: Final = "popular-1"
MAX_AGE: Final = timedelta(hours=24)
HALF_LIFE: Final = timedelta(hours=3)
# Below this, a post is known to a few friends rather than popular.
MIN_LIKERS: Final = 5
# More than a reader scrolls through in one visit.
PER_LANGUAGE: Final = 200
# Some candidates fail the check or have an author with better posts.
SPARE: Final = 1.5
# Labels that authors put on their own posts.
UNSAFE: Final = ("porn", "sexual", "nudity", "graphic-media", "!hide", "!warn")
# "pt-BR" and "pt" are one language.
LANGUAGES: Final = "list_distinct(list_transform({}, lambda code: split_part(lower(code), '-', 1)))"

_SETUP: Final = """
CREATE TEMP TABLE inactive AS
SELECT did FROM account_events WHERE event = 'status' GROUP BY did HAVING NOT arg_max(active, (seen_at, seq));
CREATE TEMP TABLE removed AS SELECT DISTINCT did, rkey FROM deletes WHERE collection = 'post';
CREATE TEMP TABLE undone AS
SELECT did, rkey, max(seen_at) AS undone_at FROM deletes WHERE collection = 'like' GROUP BY did, rkey;
CREATE TEMP TABLE found (did VARCHAR, rkey VARCHAR, seen_at TIMESTAMPTZ, langs VARCHAR[]);
CREATE TEMP TABLE hits (id INTEGER, liker UBIGINT, age_s FLOAT);
"""
# Posts and likes are read one hour at a time. A whole day at once would need several times the memory.
_POST_COLUMNS: Final = ("did", "rkey", "seen_at", "langs", "reply_parent", "labels")
_LIKE_COLUMNS: Final = ("did", "rkey", "seen_at", "subject_did", "subject_rkey")
_POSTS_OF_AN_HOUR: Final = """
INSERT INTO found
SELECT did, rkey, seen_at, langs FROM posts ANTI JOIN removed USING (did, rkey) ANTI JOIN inactive USING (did)
WHERE reply_parent IS NULL AND NOT list_has_any(labels, $unsafe)
"""
# Numbers and hashes stand in for keys and account ids from here on. They need a third of the memory.
_NUMBERED: Final = f"""
CREATE TEMP TABLE eligible AS
SELECT row_number() OVER ()::INTEGER AS id, did, rkey, min(seen_at) AS seen_at,
    {LANGUAGES.format("any_value(langs)")} AS languages
FROM found GROUP BY did, rkey
"""
_LIKES_OF_AN_HOUR: Final = """
INSERT INTO hits
SELECT p.id, hash(l.did), epoch($as_of - l.seen_at)
FROM likes l
JOIN eligible p ON p.did = l.subject_did AND p.rkey = l.subject_rkey
LEFT JOIN undone u ON u.did = l.did AND u.rkey = l.rkey
WHERE l.did <> l.subject_did
  AND (u.undone_at IS NULL OR u.undone_at < l.seen_at)
  AND l.did NOT IN (SELECT did FROM inactive)
"""
# An empty language stands for the list of all languages.
_BEST_PER_LANGUAGE: Final = """
SELECT DISTINCT id FROM (
    SELECT s.id, s.score, unnest(list_append(p.languages, '')) AS language
    FROM {scores} s JOIN eligible p USING (id) WHERE s.likers >= $min_likers
) QUALIFY row_number() OVER (PARTITION BY language ORDER BY score DESC, id) <= {wanted}
"""
_SCORE: Final = "count(*) AS likers, sum(pow(0.5, age_s / $half_life_s)) AS score"
# Counting every account only once is expensive, so it is done for the contenders. The rough count is never
# too low.
_RANKED: Final = f"""
WITH rough AS (
    SELECT id, {_SCORE} FROM hits GROUP BY id
), contenders AS (
    {_BEST_PER_LANGUAGE.format(scores="rough", wanted="2 * $wanted")}
), scores AS (
    SELECT id, {_SCORE} FROM (
        SELECT id, liker, max(age_s) AS age_s FROM hits SEMI JOIN contenders USING (id) GROUP BY id, liker
    ) GROUP BY id
), best AS (
    {_BEST_PER_LANGUAGE.format(scores="scores", wanted="$wanted")}
)
SELECT p.did, p.rkey, p.seen_at, p.languages, s.likers, s.score
FROM best JOIN scores s USING (id) JOIN eligible p USING (id)
ORDER BY s.score DESC, p.did, p.rkey
"""


@dataclass(frozen=True, slots=True)
class Candidate:
    """A post that may be listed. ``languages`` are two or three letter codes named by the author's app."""

    did: str
    rkey: str
    seen_at: datetime
    languages: tuple[str, ...]
    likers: int
    score: float

    @property
    def uri(self) -> str:
        return f"at://{self.did}/app.bsky.feed.post/{self.rkey}"


def candidates(store: Store, as_of: datetime) -> list[Candidate]:
    """Return the best posts of every language at ``as_of``, highest score first.

    Only hours before ``as_of`` are read. Replies are left out, because they make little sense on their own.
    """
    start = as_of - MAX_AGE
    hours = [start + HOUR * n for n in range(int(MAX_AGE / HOUR))]
    con = duckdb.connect(config=DUCKDB)
    try:
        for name in ("deletes", "account_events"):
            con.register(name, store.stored(name, start, as_of))
        con.execute(_SETUP)
        for name, columns, statement, values in (
            ("posts", _POST_COLUMNS, _POSTS_OF_AN_HOUR, {"unsafe": list(UNSAFE)}),
            ("likes", _LIKE_COLUMNS, _LIKES_OF_AN_HOUR, {"as_of": as_of}),
        ):
            stored = store.snapshot(name, start, as_of)
            for hour in hours:
                con.register(name, stored.scan(hour, hour + HOUR, columns))
                con.execute(statement, values).fetchall()
            if name == "posts":
                con.execute(_NUMBERED).fetchall()
        rows = con.execute(
            _RANKED,
            {
                "half_life_s": HALF_LIFE.total_seconds(),
                "min_likers": MIN_LIKERS,
                "wanted": round(PER_LANGUAGE * SPARE),
            },
        ).fetchall()
    finally:
        con.close()
    return [
        Candidate(did, rkey, seen_at, tuple(sorted(languages)), likers, score)
        for did, rkey, seen_at, languages, likers, score in rows
    ]


def latest(store: Store) -> datetime | None:
    """Return the end of the newest complete hour."""
    ledger = store.ledger()
    return max(ledger) + HOUR if ledger else None
