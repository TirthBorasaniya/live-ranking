"""Shows the list for one account on a page of this computer, next to the popular posts.

It reads the last day of the live stream into memory, and goes on with it while the page is open. No file is
written, and nothing about anybody gets older than 24 hours. When the command ends, everything is gone.

The page has only the addresses of posts. The browser gets the posts from Bluesky, so what an author deletes
or hides does not appear. The lists have no names at first, because these change how one sees the posts.
"""

import asyncio
import html
import json
import logging
import re
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from random import Random, SystemRandom
from string import Template
from threading import Event as Flag
from threading import Thread
from typing import Any, Final

import httpx
import orjson

from live_ranking.feed.check import APPVIEW, PostCheck
from live_ranking.feed.personal import ALGORITHM, RANK
from live_ranking.live.following import SECOND_US, Follower
from live_ranking.live.ranker import LiveRanker
from live_ranking.live.running import post_check
from live_ranking.live.service import RankingService
from live_ranking.live.state import State
from live_ranking.live.teaching import taught
from live_ranking.ranking.protocol import HOUR_US
from live_ranking.serving import server
from live_ranking.serving.web import Request, Response
from live_ranking.sources.live import HOSTS, LiveSource

log = logging.getLogger(__name__)

# Whole hours in memory, next to the current one. So nothing is older than 24 hours.
HOURS: Final = 23
# Reading a day takes a part of an hour. If that part reaches into the next hour, an hour less is read.
_READING_US: Final = 45 * 60 * SECOND_US
# A day of the stream has about 10 GB. Something is wrong if it is much more.
MOST_BYTES: Final = 15_000_000_000
POSTS: Final = 25
THREADS: Final = 4
_TOLD_EVERY_S: Final = 30.0
# The day is read when the state is less than this behind.
_PRESENT_US: Final = 60 * SECOND_US
_HANDLE: Final = re.compile(r"[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+")
_ACCOUNT: Final = re.compile(r"did:[a-z]+:[A-Za-z0-9._:%-]+")
_EMBED: Final = "https://embed.bsky.app"
# The three methods that find posts, by the names of their places.
_FOUND_BY: Final = {
    "shared_place": "among posts that people with your likes liked",
    "authors_place": "among new posts of authors whose posts you liked",
    "popular_place": "among the popular posts",
}


class NotShown(Exception):
    """The page cannot be made. The message says what to do."""


def account(handle: str, *, transport: httpx.BaseTransport | None = None) -> str:
    """Return the id of an account, which Bluesky's public directory knows by the handle."""
    if _ACCOUNT.fullmatch(handle):
        return handle
    if not _HANDLE.fullmatch(handle := handle.removeprefix("@")):
        raise NotShown("give a handle, such as name.bsky.social")
    try:
        with httpx.Client(timeout=15, transport=transport) as client:
            path = f"{APPVIEW}/xrpc/com.atproto.identity.resolveHandle"
            answer = client.get(path, params={"handle": handle})
        return str(answer.raise_for_status().json()["did"])
    except httpx.HTTPStatusError as error:
        raise NotShown("Bluesky does not know this handle") from error
    except (httpx.HTTPError, ValueError, KeyError) as error:
        raise NotShown("Bluesky did not answer, try again") from error


def show(
    folder: Path,
    handle: str,
    *,
    languages: Sequence[str] = ("en",),
    port: int = 0,
    look_back_h: float | None = None,
    open_h: float = 2.0,
    source: LiveSource | None = None,
    check: PostCheck | None = None,
) -> None:
    """Read the last day, and answer with the page until it is stopped or has been open for some hours."""
    name, model = taught(folder)
    reader, source = account(handle), source or LiveSource(HOSTS[0])
    now_us = round(time.time() * SECOND_US)
    begin_us = (now_us + _READING_US) // HOUR_US * HOUR_US - HOURS * HOUR_US
    if look_back_h is not None:
        begin_us = max(begin_us, now_us - round(look_back_h * HOUR_US))
    state = State(hours=HOURS, known_us=begin_us)
    follower = Follower(state, source, None)
    ranker = LiveRanker(state, model)
    service = RankingService(ranker, f"{ALGORITHM}-{name}", check or post_check())
    viewer = Viewer(service, follower, handle, reader, languages, begin_us)
    ended = Flag()
    Thread(target=follower.run, name="follower", daemon=True).start()
    Thread(target=_tell, args=(viewer, source, port, ended), name="progress", daemon=True).start()
    try:
        asyncio.run(server.run(viewer.handle, port, threads=THREADS, until=_after(viewer, ended, open_h)))
    finally:
        ended.set()
        follower.stop()
    if source.bytes_read > MOST_BYTES and not viewer.ready():
        raise NotShown(f"stopped, because the day has more than {MOST_BYTES / 1e9:.0f} GB")


def _after(viewer: "Viewer", ended: Flag, open_h: float) -> Callable[[], bool]:
    """Return a question that is answered with yes when the page has been open for long enough."""
    ready_at: list[float] = []

    def over() -> bool:
        if viewer.ready() and not ready_at:
            ready_at.append(time.monotonic())
        return ended.is_set() or (bool(ready_at) and time.monotonic() - ready_at[0] > open_h * 3600)

    return over


def _tell(viewer: "Viewer", source: LiveSource, port: int, ended: Flag) -> None:
    """Say in the terminal how far the day is read. Stop if it is far too much."""
    print(
        f"Open http://{server.HOST}:{port} in a browser. It shows how far the last day is read.",
        file=sys.stderr,
    )
    told_at = time.monotonic()
    while not viewer.ready() and not ended.wait(0.5):
        if time.monotonic() - told_at > _TOLD_EVERY_S:
            print(f"{viewer.progress()}, {source.bytes_read / 1e9:.1f} GB", file=sys.stderr)
            told_at = time.monotonic()
        if source.bytes_read > MOST_BYTES:
            ended.set()
    if not ended.is_set():
        print("The lists are ready. Ctrl-C ends it, and then everything is gone.", file=sys.stderr)


class Viewer:
    """Answers with a page that has two lists for one account."""

    def __init__(
        self,
        service: RankingService,
        follower: Follower,
        handle: str,
        reader: str,
        languages: Sequence[str],
        begin_us: int,
        *,
        draw: Random | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.follower = follower
        self._service, self._handle, self._reader = service, handle, reader
        self._languages, self._begin_us = languages, begin_us
        self._draw, self._clock = draw or SystemRandom(), clock
        self._began, self._ready = clock(), False

    def ready(self) -> bool:
        """Say whether the day has been read up to the present."""
        self._ready |= self.follower.ready.is_set() and self.follower.behind_us() < _PRESENT_US
        return self._ready

    def handle(self, request: Request) -> Response:
        if (request.method, request.path) != ("GET", "/"):
            return Response(404)
        if not self.ready():
            return _page(_WAITING, title="Reading the last day", progress=self.progress())
        popular = self._service.popular(self._reader, self._languages, POSTS)
        question = {"reader": self._reader, "seen": [], "count": POSTS}
        answer = orjson.loads(self._service.handle(Request("POST", RANK, body=orjson.dumps(question))).body)
        nothing = [""] * len(popular)
        if "reason" in answer or not popular:
            reason = _REASONS.get(answer.get("reason", ""), _NOT_CHECKED)
            posts = _posts("a", popular, nothing)
            return _page(_ONE_LIST, title="Popular posts", reason=reason, posts=posts)
        names, rows = answer["numbers"]["names"], answer["numbers"]["values"]
        why = [_why(dict(zip(names, row, strict=True))) for row in rows]
        lists = [
            ("the list that is made for you", [uri for uri, _ in answer["posts"]], why),
            ("the popular posts", popular, nothing),
        ]
        if self._draw.random() < 0.5:
            lists.reverse()
        (name_a, posts_a, why_a), (name_b, posts_b, why_b) = lists
        return _page(
            _TWO_LISTS,
            title="Two lists",
            handle=html.escape(self._handle),
            likes=answer["likes"],
            seconds=f"{max(self.follower.behind_us() / SECOND_US, 0):.0f}",
            name_a=name_a,
            posts_a=_posts("a", posts_a, why_a),
            name_b=name_b,
            posts_b=_posts("b", posts_b, why_b),
        )

    def progress(self) -> str:
        """Say how much of the day is read, and how long the rest will take."""
        read_us = self.follower.state.known_us - self._begin_us
        share = read_us / max(read_us + self.follower.behind_us(), 1)
        left_s = (self._clock() - self._began) * (1 - share) / share if share > 0.01 else None
        left = "" if left_s is None else f", about {max(round(left_s / 60), 1)} more minutes"
        return f"{share:.0%} of the last day is read{left}"


def _posts(side: str, uris: Sequence[str], why: Sequence[str]) -> str:
    """Return the posts of a list as frames, which the browser fills when they come into view."""
    items = []
    for place, (uri, reason) in enumerate(zip(uris, why, strict=True), start=1):
        name = f"{side}{place}"
        path = html.escape(uri.removeprefix("at://"))
        note = f'<p class="secret">{html.escape(reason)}</p>' if reason else ""
        items.append(
            f'<li><iframe id="{name}" src="{_EMBED}/embed/{path}?id={name}&amp;colorMode=system"'
            f' loading="lazy" referrerpolicy="no-referrer" title="Post {place}"></iframe>{note}</li>'
        )
    return "\n".join(items)


def _why(numbers: dict[str, float | None]) -> str:
    """Say which methods found a post, and at which place."""
    found = [(place, what) for name, what in _FOUND_BY.items() if (place := numbers[name]) is not None]
    return "; ".join(f"place {place:.0f} {what}" for place, what in sorted(found))


def _page(body: Template, *, title: str, **values: Any) -> Response:
    page = _PAGE.substitute(
        title=title,
        refresh='<meta http-equiv="refresh" content="10">' if body is _WAITING else "",
        body=body.substitute(title=title, **values),
        embed=json.dumps(_EMBED),
    )
    headers = {"content-type": "text/html; charset=utf-8", "cache-control": "no-store"}
    return Response(200, page.encode(), headers)


_NOT_CHECKED: Final = "Bluesky did not check all of the posts in time. Reload the page."
_REASONS: Final = {
    "no likes": "The stream has no like of yours from the last 24 hours. Like some posts on Bluesky, wait a"
    " few seconds, and reload the page. These are the popular posts:",
    "behind": "The stream is more than an hour behind. Reload the page in a few minutes.",
}
_PAGE: Final = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$title</title>
$refresh
<style>
:root { color-scheme: light dark }
body { font: 16px/1.5 system-ui, sans-serif; max-width: 1240px; margin: 0 auto; padding: 1.5rem }
header { max-width: 44rem }
h1 { font-size: 1.5rem; margin: 0 0 .5rem }
h2 { font-size: 1.1rem; position: sticky; top: 0; margin: 0; padding: .6rem 0; background: Canvas }
main { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 24rem), 1fr)); gap: 2rem }
ol { list-style: none; margin: 0; padding: 0 }
li { margin-bottom: 1rem }
iframe { display: block; width: 100%; height: 16rem; border: 0 }
label { display: inline-block; margin: .5rem 0 1rem; padding-left: .3rem }
.secret { display: none; font-weight: normal; opacity: .75; margin: .2rem 0 0 }
#reveal:checked ~ main .secret { display: revert }
</style>
</head>
<body>
$body
<script>
addEventListener("message", (event) => {
  if (event.origin !== $embed || !event.data.height) return;
  const frame = document.getElementById(event.data.id);
  if (frame) frame.style.height = event.data.height + "px";
});
</script>
</body>
</html>
""")
_WAITING: Final = Template("""<header>
<h1>$title</h1>
<p>$progress.</p>
<p>The page looks again every ten seconds, and shows the lists when they are ready.</p>
</header>
""")
_ONE_LIST: Final = Template("""<header>
<h1>$title</h1>
<p>$reason</p>
</header>
<main><section><ol>
$posts
</ol></section></main>
""")
_TWO_LISTS: Final = Template("""<header>
<h1>Which list do you like more?</h1>
<p>Both have posts for <b>$handle</b>. One is made from what you liked in the last 24 hours ($likes posts),
the other has the most popular posts. Read some of each, choose a list, and then look which is which.</p>
<p>What you like on Bluesky counts after a few seconds: the data are $seconds seconds old. Reload the page for
new lists.</p>
</header>
<input type="checkbox" id="reveal"><label for="reveal">Show which is which</label>
<main>
<section><h2>List A<span class="secret">: $name_a</span></h2><ol>
$posts_a
</ol></section>
<section><h2>List B<span class="secret">: $name_b</span></h2><ol>
$posts_b
</ol></section>
</main>
""")
