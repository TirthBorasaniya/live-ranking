"""The process of the live ranking. One thread follows the stream, and others answer the feed function."""

import asyncio
import time
from pathlib import Path
from threading import Thread
from typing import Final

from live_ranking.events import Source
from live_ranking.feed.check import PostCheck
from live_ranking.feed.personal import ALGORITHM
from live_ranking.live.following import SECOND_US, Follower, begin
from live_ranking.live.ranker import LiveRanker
from live_ranking.live.service import CHECK_S, ENOUGH_AFTER_S, RankingService
from live_ranking.live.teaching import taught
from live_ranking.ranking.protocol import HOUR_US
from live_ranking.serving import server
from live_ranking.sources.live import HOSTS, LiveSource

# The copy of the state lies next to the model. Both come from what people did, and are as private.
COPY: Final = "live-state"
# Requests that are answered at the same time. Most of their time is waiting for Bluesky.
THREADS: Final = 8
# How long to wait at the end until the last copy is written.
_LEAVING_S: Final = 20.0


def post_check() -> PostCheck:
    """Return a check that fits into the time for an answer. Posts that take too long are left out."""
    return PostCheck(patience_s=CHECK_S, attempts=1, hurry_s=ENOUGH_AFTER_S)


def start(
    folder: Path, source: Source, check: PostCheck, *, look_back_us: int
) -> tuple[RankingService, Follower, Thread]:
    """Go on from the last copy, or from some time ago. Return when the state is recent enough to be asked."""
    name, model = taught(folder)
    state = begin(folder / COPY, round(time.time() * SECOND_US), look_back_us)
    follower = Follower(state, source, folder / COPY)
    thread = Thread(target=follower.run, name="follower", daemon=True)
    thread.start()
    follower.ready.wait()
    return RankingService(LiveRanker(state, model), f"{ALGORITHM}-{name}", check), follower, thread


def serve(folder: Path, port: int, look_back_h: float) -> None:
    """Follow Bluesky's live stream and answer the feed function until this process is asked to stop."""
    look_back_us = round(look_back_h * HOUR_US)
    service, follower, thread = start(folder, LiveSource(HOSTS[0]), post_check(), look_back_us=look_back_us)
    asyncio.run(server.run(service.handle, port, threads=THREADS))
    follower.stop()
    thread.join(_LEAVING_S)
