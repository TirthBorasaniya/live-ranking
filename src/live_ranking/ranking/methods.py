"""Ways to order the posts that a case may offer.

Both methods read ``posts`` and ``likes`` only up to the moment that a case names, so the same code serves an
hourly job and a live one. They offer the same posts, which ``cases`` defines, and differ only in the order.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

import duckdb

from live_ranking.feed.popular import HALF_LIFE, MIN_LIKERS
from live_ranking.ranking.cases import UNFIT
from live_ranking.ranking.events import run
from live_ranking.ranking.protocol import HOUR_US, LOOK_BACK_US

POPULAR: Final = "popular"
# The number of posts that a method finds for the next step of the ranking.
LENGTH: Final = 500
# Popular posts in reserve, because a case may not offer all of them.
_SPARE: Final = 500
# More cases at once need more memory.
_BATCH: Final = 2_000


@dataclass(frozen=True, slots=True)
class SharedLikes:
    """Finds people who liked the same posts as the reader, and orders posts by how these people like them.

    1. The last ``likes`` likes of the reader are looked up, and who else liked these posts. A post with n
       likers counts 1 / n ** ``rare`` for each of them.
    2. The sum of a person who gave n likes in the last day is divided by n ** ``busy``. The ``people`` with
       the highest sums are kept.
    3. Each of them adds this number to every post that they liked. It loses half of its weight for every
       ``half_life_h`` hours since that like.

    With 1 for ``rare`` and ``busy``, this is a random walk from the reader to a post, to a person who liked
    it, and to another post which that person liked.

    Likers and likes are counted at the end of the last stored hour. Of a post with more than ``likers``
    likers at that time, only the last ones are looked at, and those who came later. Shared likes are looked
    for in the last ``look_back_h`` hours.
    """

    likes: int = 50
    likers: int = 300
    people: int = 200
    rare: float = 1.0
    busy: float = 0.5
    half_life_h: float = 6.0
    look_back_h: int = LOOK_BACK_US // HOUR_US


# The values to choose from. They are tried one setting after the other, beginning with the defaults above.
CHOICES: Final[Mapping[str, tuple[float, ...]]] = {
    "likes": (20, 50, 200),
    "rare": (0, 0.5, 1),
    "busy": (0, 0.5, 1),
    "people": (50, 200, 1000),
    "half_life_h": (3, 6, 24),
}

_RECENT: Final = "since_us >= {hour} - {look_back} AND since_us < {hour} AND until_us >= {hour}"
_LAST_DAY: Final = _RECENT.replace("{look_back}", str(LOOK_BACK_US))
# What the cases of one hour have in common.
_HOUR: Final = f"""
CREATE OR REPLACE TEMP TABLE _offered AS
SELECT * FROM posts
WHERE since_us >= {{hour}} - {LOOK_BACK_US} AND since_us < {{hour}} + 2 * {HOUR_US}
  AND NOT reply AND NOT unsafe;
CREATE OR REPLACE TEMP TABLE _busy AS
SELECT reader, count(*) AS likes FROM likes WHERE {_LAST_DAY} GROUP BY reader;
CREATE OR REPLACE TEMP TABLE _popular AS
WITH scores AS (
    SELECT post, sum(pow(0.5, ({{hour}} - since_us) / {HALF_LIFE.total_seconds() * 1e6})) AS score
    FROM likes WHERE {_LAST_DAY} GROUP BY post HAVING count(*) >= {MIN_LIKERS}
)
SELECT * FROM (
    SELECT unnest(list_append(p.languages, '*')) AS language, s.post, s.score
    FROM scores s JOIN _offered p USING (post) WHERE p.since_us < {{hour}} AND p.until_us >= {{hour}}
) QUALIFY row_number() OVER (PARTITION BY language ORDER BY score::FLOAT DESC, post) <= {{length}}
"""
_LINKS: Final = f"""
CREATE OR REPLACE TEMP TABLE _likers AS
SELECT post, count(*) AS likers FROM likes WHERE {_RECENT} GROUP BY post;
CREATE OR REPLACE TEMP TABLE _crowded AS
SELECT post, list_min(max(since_us, {{likers}})) AS first_us FROM likes
SEMI JOIN (FROM _likers WHERE likers > {{likers}}) USING (post) WHERE {_RECENT} GROUP BY post;
CREATE OR REPLACE TEMP TABLE _links AS
SELECT l.* FROM likes l LEFT JOIN _crowded c USING (post)
WHERE l.since_us >= greatest({{hour}} - {{look_back}}, c.first_us) AND l.since_us < {{hour}} + 2 * {HOUR_US}
"""
_CASES: Final = """
CREATE OR REPLACE TEMP TABLE _batch AS
SELECT *, {known} AS known_us FROM cases WHERE id BETWEEN {first} AND {last}
"""
# Orders posts by score, without those that the case may not offer. Sums of the same numbers differ in their
# last digits from run to run, so scores are compared as short numbers.
_ORDERED: Final = f"""
CREATE OR REPLACE TEMP TABLE {{table}} AS
SELECT r.case_id, r.post, r.score,
    row_number() OVER (PARTITION BY r.case_id ORDER BY r.score::FLOAT DESC, r.post) AS place
FROM ({{rows}}) r JOIN _batch c ON c.id = r.case_id JOIN _offered p ON p.post = r.post
LEFT JOIN liked k ON k.case_id = r.case_id AND k.post = r.post
WHERE {UNFIT} IS NULL QUALIFY place <= {{length}}
"""
# A reader whose languages are not known is offered all of them.
_POPULAR_POSTS: Final = """
SELECT DISTINCT b.id AS case_id, l.post, l.score
FROM (SELECT id, unnest(if(len(languages) = 0, ['*'], languages)) AS language FROM _batch) b
JOIN _popular l USING (language)
"""
_KNOWN: Final = "l.since_us < c.known_us AND l.until_us >= c.known_us AND l.since_us >= c.known_us - {}"
_CLOSEST: Final = f"""
CREATE OR REPLACE TEMP TABLE _closest AS
WITH last_likes AS (
    SELECT c.id, c.reader, c.known_us, l.post FROM _batch c JOIN likes l USING (reader)
    WHERE {_KNOWN.format("{look_back}")}
    QUALIFY row_number() OVER (PARTITION BY c.id ORDER BY l.since_us DESC, l.post) <= {{likes}}
), people AS (
    SELECT c.id, l.reader AS person, sum(pow(coalesce(n.likers, 1), -{{rare}})) AS weight
    FROM last_likes c JOIN _links l USING (post) LEFT JOIN _likers n USING (post)
    WHERE {_KNOWN.format("{look_back}")} AND l.reader <> c.reader GROUP BY c.id, l.reader
), weighed AS (
    SELECT p.id, p.person, p.weight * pow(coalesce(b.likes, 1), -{{busy}}) AS weight
    FROM people p LEFT JOIN _busy b ON b.reader = p.person
)
SELECT * FROM weighed
QUALIFY row_number() OVER (PARTITION BY id ORDER BY weight::FLOAT DESC, person) <= {{people}}
"""
_THEIR_POSTS: Final = f"""
SELECT c.id AS case_id, l.post, sum(n.weight * pow(0.5, (c.known_us - l.since_us) / {{half_life}})) AS score
FROM _closest n JOIN _batch c USING (id) JOIN likes l ON l.reader = n.person SEMI JOIN _offered USING (post)
WHERE {_KNOWN.format(LOOK_BACK_US)} GROUP BY c.id, l.post
"""
_FILLED_UP: Final = """
SELECT case_id, place, post, score FROM (
    SELECT case_id, post, score, row_number() OVER (PARTITION BY case_id ORDER BY popular, before) AS place
    FROM (
        SELECT case_id, post, score, place AS before, false AS popular FROM _by_shared_likes
        UNION ALL
        SELECT case_id, post, score, place, true FROM _by_popularity SEMI JOIN _batch ON id = case_id
        ANTI JOIN _by_shared_likes USING (case_id, post)
    )
) WHERE place <= {length}
"""


def rank(
    con: duckdb.DuckDBPyConnection,
    shared: Mapping[str, SharedLikes],
    *,
    known: str = "stored_us",
    length: int = LENGTH,
    only_answers: bool = True,
) -> None:
    """Create ``lists`` with method, case_id, place, post and score, for the cases of ``draw``.

    The first method is POPULAR, the order of the feed at the end of the last stored hour. The others are the
    settings in ``shared``, each filled up with popular posts to ``length``. They know what happened before
    ``known``, a column of the cases or an expression with it. ``only_answers`` keeps nothing but the places
    of right answers. That is enough for measuring, and much smaller.
    """
    run(
        con,
        "CREATE OR REPLACE TABLE lists"
        " (method VARCHAR, case_id BIGINT, place BIGINT, post UBIGINT, score DOUBLE)",
    )
    keep = "SEMI JOIN answers USING (case_id, post)" if only_answers else ""
    add = f"INSERT INTO lists SELECT $method, case_id, place, post, score FROM ({{rows}}) {keep}"
    hours = "SELECT stored_us, min(id), max(id) FROM cases GROUP BY stored_us ORDER BY stored_us"
    for hour, first, last in con.execute(hours).fetchall():
        run(con, _HOUR.format(hour=hour, length=length + _SPARE))
        run(con, _CASES.format(known=known, first=first, last=last))
        run(con, _ORDERED.format(table="_by_popularity", rows=_POPULAR_POSTS, length=length))
        run(con, add.format(rows="FROM _by_popularity"), {"method": POPULAR})
        for name, settings in shared.items():
            look_back = settings.look_back_h * HOUR_US
            run(con, _LINKS.format(hour=hour, look_back=look_back, likers=settings.likers))
            closest = _CLOSEST.format(
                look_back=look_back,
                likes=settings.likes,
                rare=settings.rare,
                busy=settings.busy,
                people=settings.people,
            )
            theirs = _THEIR_POSTS.format(half_life=settings.half_life_h * HOUR_US)
            for start in range(first, last + 1, _BATCH):
                run(con, _CASES.format(known=known, first=start, last=min(start + _BATCH - 1, last)))
                run(con, closest)
                run(con, _ORDERED.format(table="_by_shared_likes", rows=theirs, length=length))
                run(con, add.format(rows=_FILLED_UP.format(length=length)), {"method": name})
