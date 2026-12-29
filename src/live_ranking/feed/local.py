"""The feed function on this computer. It is the service that runs on AWS, with a folder for a bucket."""

from live_ranking.feed.about import PERSONAL_KEY, RECORD_KEY
from live_ranking.feed.history import History
from live_ranking.feed.identity import Directory
from live_ranking.feed.lists import Lists
from live_ranking.feed.personal import Personal, Ranker
from live_ranking.feed.publish import COLLECTION
from live_ranking.feed.service import FeedService
from live_ranking.objects import Objects


def service(
    files: Objects,
    reader_key: bytes,
    *,
    publisher: str,
    contact: str,
    hostname: str = "localhost",
    ranker: str | None = None,
    directory: Directory | None = None,
) -> FeedService:
    """Set up the popular feed, and the personal one if there is the address of a ranker."""
    feeds, history = f"at://{publisher}/{COLLECTION}", History(files, reader_key)
    return FeedService(
        hostname=hostname,
        feed_uri=f"{feeds}/{RECORD_KEY}",
        contact=contact,
        lists=Lists(files),
        history=history,
        directory=directory or Directory(),
        personal=Personal(f"{feeds}/{PERSONAL_KEY}", Ranker(ranker), history) if ranker else None,
    )
