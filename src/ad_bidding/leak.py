"""Shows that the user tags of the ad logs give the clicks away, which is why no model may use them.

In season 2, a viewer has the same tags on every day of the week, also before a click. Yet who has a tag
depends on the day of the click. So the profiles were written later, from the clicks. A model that uses them
looks far better than it is.
"""

from pathlib import Path
from typing import Any, Final

import duckdb

from ad_bidding.dataset import open_training

# What is known about an ad before it is shown, apart from the viewer's tags.
CONTEXT: Final = (
    "creative", "region", "city", "exchange", "site", "slot",
    "width", "height", "visibility", "format", "hour",
)  # fmt: skip
# A tag has to be on this many clicks of a campaign before it is named.
ENOUGH: Final = 30

_PROFILES: Final = """
SELECT season, count(*) AS viewers, avg((profiles = 1)::INTEGER) AS unchanged FROM (
    SELECT season, viewer, count(DISTINCT coalesce(tags, '')) AS profiles
    FROM tagged GROUP BY season, viewer HAVING count(DISTINCT day) > 1
) GROUP BY season ORDER BY season
"""
_STRONGEST: Final = """
CREATE TEMP TABLE strongest AS
WITH totals AS (
    SELECT campaign, count(*) AS ads, sum(clicked::INTEGER) AS clicks FROM tagged GROUP BY campaign
), per_tag AS (
    SELECT campaign, tag, count(*) AS ads, sum(clicked::INTEGER) AS clicks
    FROM (SELECT campaign, clicked, unnest(string_split(tags, ',')) AS tag FROM tagged) GROUP BY campaign, tag
)
SELECT p.campaign, p.tag, p.clicks / p.ads AS rate_with,
    (t.clicks - p.clicks) / (t.ads - p.ads) AS rate_without,
    p.clicks / t.clicks AS share_of_clicks, p.ads / t.ads AS share_of_ads
FROM per_tag p JOIN totals t USING (campaign) WHERE p.clicks >= $enough AND p.ads < t.ads
QUALIFY row_number() OVER (
    PARTITION BY p.campaign ORDER BY rate_with / ((t.clicks - p.clicks + 0.5) / (t.ads - p.ads)) DESC
) = 1
"""
_WHO_HAS_IT: Final = """
SELECT campaign, coalesce(strftime(clicked_on, '%Y-%m-%d'), 'never'), avg(has_tag::INTEGER) FROM (
    SELECT campaign, viewer, min(day) FILTER (clicked) AS clicked_on,
        bool_or(list_contains(string_split(coalesce(tags, ''), ','), tag)) AS has_tag
    FROM tagged JOIN strongest USING (campaign) GROUP BY campaign, viewer
) GROUP BY ALL ORDER BY ALL
"""
# The log-odds of a click for every value, learned on all days but the last. Rare values count little.
_WEIGHTS: Final = """
INSERT INTO weights
SELECT '{group}', campaign, '{column}', value,
    ln((sum(clicked::INTEGER) + 0.5) / (any_value(all_clicks) + 1))
    - ln((sum((NOT clicked)::INTEGER) + 0.5) / (any_value(all_others) + 1))
FROM (SELECT campaign, clicked, {values} AS value FROM tagged WHERE day < last_day)
JOIN totals USING (campaign) GROUP BY campaign, value
"""
_SCORES: Final = """
INSERT INTO scores
SELECT '{group}', bid_id, sum(weight) FROM (
    SELECT campaign, bid_id, {values} AS value FROM tagged WHERE day = last_day
) t JOIN weights w ON w.campaign = t.campaign AND w.value = t.value AND w.part = '{column}' GROUP BY bid_id
"""
# The probability that a clicked ad scores higher than one that was not clicked. Ties count half.
_QUALITY: Final = """
WITH scored AS (
    SELECT t.campaign, t.clicked, coalesce(sum(s.score), 0) AS score
    FROM tagged t LEFT JOIN scores s ON s.bid_id = t.bid_id AND list_contains($groups, s.part)
    WHERE t.day = t.last_day GROUP BY t.campaign, t.bid_id, t.clicked
), ranked AS (
    SELECT campaign, clicked, rank() OVER (PARTITION BY campaign ORDER BY score)
        + (count(*) OVER (PARTITION BY campaign, score) - 1) / 2 AS position FROM scored
)
SELECT campaign, sum(clicked::INTEGER) AS clicks, (sum(position) FILTER (clicked) - clicks * (clicks + 1) / 2)
    / (clicks * (count(*) - clicks)) AS quality FROM ranked GROUP BY campaign
"""


def report(folder: Path) -> dict[str, Any]:
    """Measure on the training days what the tags know, and how well they rank the clicks of the last day."""
    con = open_training(folder)
    try:
        return _report(con, folder)
    finally:
        con.close()


def _report(con: duckdb.DuckDBPyConnection, folder: Path) -> dict[str, Any]:
    con.execute(f"""CREATE TEMP TABLE tagged AS
        SELECT a.*, t.tags, max(day) OVER (PARTITION BY campaign) AS last_day
        FROM ads a JOIN read_parquet('{folder}/tags/training/*.parquet') t USING (bid_id)""")
    con.execute("""CREATE TEMP TABLE totals AS
        SELECT campaign, sum(clicked::INTEGER) AS all_clicks, sum((NOT clicked)::INTEGER) AS all_others
        FROM tagged WHERE day < last_day GROUP BY campaign""")
    con.execute(
        """CREATE TEMP TABLE weights
        (kind VARCHAR, campaign VARCHAR, part VARCHAR, value VARCHAR, weight DOUBLE)"""
    )
    con.execute("CREATE TEMP TABLE scores (part VARCHAR, bid_id VARCHAR, score DOUBLE)")
    columns = [("context", name, f"coalesce({name}::VARCHAR, '')") for name in CONTEXT]
    for group, column, values in [
        *columns,
        ("tags", "tags", "unnest(string_split(coalesce(tags, ''), ','))"),
    ]:
        for statement in (_WEIGHTS, _SCORES):
            con.execute(statement.format(group=group, column=column, values=values)).fetchall()

    def quality(*groups: str) -> dict[str, tuple[int, float]]:
        found = con.execute(_QUALITY, {"groups": list(groups)}).fetchall()
        return {campaign: (int(clicks), value) for campaign, clicks, value in found}

    context, tags, both = quality("context"), quality("tags"), quality("context", "tags")
    names = ("tag", "click_rate_with", "click_rate_without", "share_of_clicks", "share_of_ads")
    con.execute(_STRONGEST, {"enough": ENOUGH}).fetchall()
    strongest: dict[str, dict[str, Any]] = {
        campaign: dict(zip(names, facts, strict=True)) | {"share_of_viewers_with_it_by_first_click": {}}
        for campaign, *facts in con.execute("FROM strongest").fetchall()
    }
    for campaign, day, share in con.execute(_WHO_HAS_IT).fetchall():
        strongest[campaign]["share_of_viewers_with_it_by_first_click"][day] = share
    return {
        "profiles": {
            f"season {season}": {
                "viewers_with_ads_on_several_days": viewers,
                "share_with_unchanged_tags": share,
            }
            for season, viewers, share in con.execute(_PROFILES).fetchall()
        },
        "campaigns": {
            campaign: {
                "clicks_on_last_day": context[campaign][0],
                "auc": {
                    "context": context[campaign][1],
                    "tags": tags[campaign][1],
                    "context_and_tags": both[campaign][1],
                },
                "strongest_tag": strongest.get(campaign),
            }
            for campaign in sorted(context)
        },
    }
