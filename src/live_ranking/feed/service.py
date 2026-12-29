"""Answers the requests of a Bluesky feed generator. Knows nothing about the web server in front of it."""

import logging
import re
import secrets
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final

import orjson

from live_ranking.feed.about import PERSONAL_KEY, RECORD_KEY
from live_ranking.feed.history import History, Reaction, Shown
from live_ranking.feed.identity import Directory, Unverified, verify
from live_ranking.feed.limits import within
from live_ranking.feed.lists import VERSION, Entry, Lists, NoList, RankedList
from live_ranking.feed.personal import LENGTH, POPULAR_S, TOKEN_S, NotPersonal, Personal
from live_ranking.feed.privacy import privacy_page
from live_ranking.feed.visits import VISIT
from live_ranking.serving.web import Request, Response

log = logging.getLogger(__name__)

SKELETON: Final = "app.bsky.feed.getFeedSkeleton"
INTERACTIONS: Final = "app.bsky.feed.sendInteractions"
DESCRIBE: Final = "app.bsky.feed.describeFeedGenerator"
MAX_LIMIT: Final = 100
DEFAULT_LIMIT: Final = 50
MAX_BODY: Final = 200_000
MAX_REACTIONS: Final = 500
MAX_LANGUAGES: Final = 10
# What Bluesky's app reports to feeds of other people, with the names used in the log.
EVENTS: Final = {
    f"app.bsky.feed.defs#{name}": short
    for name, short in {
        "interactionSeen": "seen",
        "interactionLike": "like",
        "interactionRepost": "repost",
        "interactionReply": "reply",
        "interactionQuote": "quote",
        "interactionFollow": "follow",
        "interactionShare": "share",
        "requestLess": "less",
        "requestMore": "more",
    }.items()
}
_LANGUAGE: Final = re.compile(r"[a-z]{2,3}")
_POST: Final = re.compile(
    r"at://did:[a-z]+:[A-Za-z0-9._:%-]{1,200}/app\.bsky\.feed\.post/[A-Za-z0-9._:~-]{1,512}"
)
_REQUEST_ID: Final = re.compile(r"[0-9a-f]{32}")


class Refused(Exception):
    """An error in the form that Bluesky's servers pass on to the reader's app."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error


class FeedService:
    """The feed of popular posts, and next to it, if there is a ranker, one with a list for each reader.

    Everyone gets the same popular posts, so there a reader only has to be known for the log.
    """

    def __init__(
        self,
        *,
        hostname: str,
        feed_uri: str,
        contact: str,
        lists: Lists,
        history: History,
        directory: Directory,
        personal: Personal | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.did = f"did:web:{hostname}"
        self.origin = f"https://{hostname}"
        self.feed_uri = feed_uri
        self._contact = contact
        self.lists = lists
        self._history = history
        self._directory = directory
        self._personal = personal
        self._now = now
        self._routes = {
            ("GET", "/.well-known/did.json"): self._identity,
            ("GET", f"/xrpc/{DESCRIBE}"): self._describe,
            ("GET", f"/xrpc/{SKELETON}"): self._skeleton,
            ("POST", f"/xrpc/{INTERACTIONS}"): self._interactions,
            ("GET", "/privacy"): self._privacy,
        }

    def handle(self, request: Request) -> Response:
        """Answer a request. Never raises: what goes wrong inside is logged and answered with a 500."""
        try:
            route = self._routes.get((request.method, request.path))
            if route is None:
                raise Refused(404, "NotFound", "there is nothing here")
            return route(request)
        except Refused as error:
            return _json(error.status, {"error": error.error, "message": str(error)})
        except NoList as error:
            log.error("no list to show", extra={"reason": str(error)})
            return _json(503, {"error": "NotReady", "message": "the feed has no posts yet"})
        except Exception:
            log.exception("request failed", extra={"path": request.path})
            return _json(500, {"error": "InternalServerError", "message": "something went wrong"})

    def _identity(self, _: Request) -> Response:
        service = {"id": "#bsky_fg", "type": "BskyFeedGenerator", "serviceEndpoint": self.origin}
        document = {"@context": ["https://www.w3.org/ns/did/v1"], "id": self.did, "service": [service]}
        return _json(200, document, cache_s=3600)

    def _describe(self, _: Request) -> Response:
        links = {"privacyPolicy": f"{self.origin}/privacy"}
        feeds = [self.feed_uri, *([self._personal.feed_uri] if self._personal else [])]
        about = {"did": self.did, "feeds": [{"uri": uri} for uri in feeds], "links": links}
        return _json(200, about, cache_s=3600)

    def _privacy(self, _: Request) -> Response:
        headers = {"content-type": "text/html; charset=utf-8", "cache-control": "public, max-age=3600"}
        page = privacy_page(self._contact, personal=self._personal is not None)
        return Response(200, page.encode(), headers)

    def _skeleton(self, request: Request) -> Response:
        feed = request.query.get("feed")
        if self._personal and feed == self._personal.feed_uri:
            return self._own_page(self._personal, request)
        if feed != self.feed_uri:
            raise Refused(400, "UnknownFeed", "this service does not have that feed")
        limit = _limit(request.query.get("limit"))
        version, start = _cursor(request.query.get("cursor"), VERSION)
        ranked = self.lists.of_visit(version)
        languages = _languages(request.headers.get("accept-language", ""))
        page, following = ranked.page(languages, start, limit)
        request_id = secrets.token_hex(16)
        # Apps ask for a single post every minute to learn whether there are new ones. Nobody sees that one.
        if limit > 1 and page and (reader := self._known_reader(request)):
            shown = Shown(RECORD_KEY, ranked.version, ranked.algorithm, languages, _posts(page))
            self._log_page(reader, self._time(), request_id, shown)
        return _page(page, request_id, _place(ranked, following))

    def _own_page(self, personal: Personal, request: Request) -> Response:
        """Answer with the list of the reader. If there is none, for whatever reason, show popular posts."""
        limit = _limit(request.query.get("limit"))
        version, start = _cursor(request.query.get("cursor"), VERSION, VISIT)
        languages = _languages(request.headers.get("accept-language", ""))
        at, request_id = self._time(), secrets.token_hex(16)
        reader, visit, reason = self._known_reader(request, within_s=TOKEN_S), None, None
        try:
            if reader is None:
                raise NotPersonal("unknown reader")
            if version is None:
                # Apps ask for one post every minute, to look for new ones. Nobody sees what they get.
                popular = self._first_popular(languages) if limit > 1 else None
                count = LENGTH if limit > 1 else 1
                visit = personal.begin(reader, at, request_id, popular, count=count)
                ranked = visit.shown()
            elif VISIT.fullmatch(version):
                ranked = personal.go_on(reader, version)
            else:
                raise NotPersonal("reads on")
            page, following = ranked.page((), start, limit)
        except NotPersonal as error:
            reason = str(error)
            log.info("popular posts instead", extra={"reason": reason})
            if version is None or VISIT.fullmatch(version):
                version, start = None, 0
            ranked = self.lists.of_visit(version)
            page, following = ranked.page(languages, start, limit)
        if limit > 1 and page and reader:
            shown = Shown(PERSONAL_KEY, ranked.version, ranked.algorithm, languages, _posts(page), reason)
            personal.keep(reader, at, request_id, shown, visit)
        # Whoever reads their own list to its end goes on with the popular posts.
        return _page(page, request_id, _place(ranked, following) or (None if reason else self._first_place()))

    def _first_popular(self, languages: list[str]) -> RankedList | None:
        """Return the first popular posts in some languages, if they are at hand."""
        try:
            popular = within(POPULAR_S, self.lists.current)
        except (NoList, TimeoutError):
            return None
        page, _ = popular.page(languages, 0, LENGTH)
        return replace(popular, entries=tuple(entry for _, entry in page))

    def _first_place(self) -> str | None:
        """Return where the popular posts begin, if there are any."""
        try:
            return _place(self.lists.current(), 0)
        except NoList:
            return None

    def _known_reader(self, request: Request, *, within_s: float | None = None) -> str | None:
        """Return the account that a page is for, or None if the request does not prove it."""
        find = partial(self._reader, request, SKELETON)
        try:
            return find() if within_s is None else within(within_s, find)
        except (Unverified, TimeoutError) as error:
            log.info("reader not known", extra={"reason": str(error) or type(error).__name__})
            return None

    def _log_page(self, reader: str, at: datetime, request_id: str, page: Shown) -> None:
        """Record the page. The feed is shown even if that fails, and the failure is reported."""
        try:
            self._history.shown(reader, at, request_id, page)
        except Exception as error:  # any failure of storage
            log.error("log failed", extra={"kind": type(error).__name__})

    def _interactions(self, request: Request) -> Response:
        try:
            reader = self._reader(request, INTERACTIONS)
        except Unverified as error:
            raise Refused(401, "AuthMissing", str(error)) from error
        if len(request.body) > MAX_BODY:
            raise Refused(413, "PayloadTooLarge", "send fewer interactions at once")
        try:
            sent = orjson.loads(request.body)["interactions"]
            if not isinstance(sent, list):
                raise TypeError("not a list")
        except (ValueError, KeyError, TypeError) as error:
            raise Refused(400, "InvalidRequest", "the body must hold a list of interactions") from error
        ignored: Counter[str] = Counter()
        reactions = [found for each in sent[:MAX_REACTIONS] if (found := _reaction(each, ignored))]
        if reactions:
            self._history.reacted(reader, self._time(), reactions)
        if ignored or len(sent) > MAX_REACTIONS:
            log.info("interactions ignored", extra={**ignored, "too_many": max(0, len(sent) - MAX_REACTIONS)})
        return _json(200, {})

    def _reader(self, request: Request, method: str) -> str:
        kind, _, token = request.headers.get("authorization", "").partition(" ")
        if kind.lower() != "bearer" or not token:
            raise Unverified("no token")
        return verify(
            token.strip(), audience=self.did, method=method, directory=self._directory, now=self._now()
        )

    def _time(self) -> datetime:
        return datetime.fromtimestamp(self._now(), UTC)


def _posts(page: list[tuple[int, Entry]]) -> list[tuple[int, str]]:
    return [(rank, entry.uri) for rank, entry in page]


def _limit(text: str | None) -> int:
    if text is None:
        return DEFAULT_LIMIT
    if not text.isascii() or not text.isdigit() or not 1 <= int(text[:6]) <= MAX_LIMIT:
        raise Refused(400, "InvalidRequest", f"limit must be between 1 and {MAX_LIMIT}")
    return int(text)


def _cursor(text: str | None, *kinds: re.Pattern[str]) -> tuple[str | None, int]:
    """Read "<list version>:<rank>", as given out with the page before. The version is of one of the kinds."""
    if not text:
        return None, 0
    version, _, rank = text.partition(":")
    known = any(kind.fullmatch(version) for kind in kinds)
    if not known or not rank.isascii() or not rank.isdigit() or len(rank) > 6:
        raise Refused(400, "InvalidRequest", "this cursor is not from this feed")
    return version, int(rank)


def _place(ranked: RankedList, rank: int | None) -> str | None:
    return None if rank is None else f"{ranked.version}:{rank}"


def _page(page: list[tuple[int, Entry]], request_id: str, place: str | None) -> Response:
    """Return a page. ``place`` is where the next one begins."""
    answer: dict[str, Any] = {"feed": [{"post": entry.uri} for _, entry in page], "reqId": request_id}
    if place is not None:
        answer["cursor"] = place
    return _json(200, answer)


def _languages(header: str) -> list[str]:
    """Read the languages that a reader chose, such as "en,pt-BR"."""
    names = (part.partition(";")[0].strip().lower().partition("-")[0] for part in header[:500].split(","))
    return list(dict.fromkeys(name for name in names if _LANGUAGE.fullmatch(name)))[:MAX_LANGUAGES]


def _reaction(sent: Any, ignored: Counter[str]) -> Reaction | None:
    """Accept what has exactly the expected form. Nothing else from outside is stored."""
    values = sent if isinstance(sent, dict) else {}
    event = EVENTS.get(str(values.get("event")))
    if event is None:
        ignored["unknown_event"] += 1
        return None
    uri, request_id = values.get("item"), values.get("reqId")
    if not isinstance(uri, str) or not _POST.fullmatch(uri):
        ignored["not_a_post"] += 1
        return None
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        ignored["unknown_page"] += 1
        return None
    return Reaction(event, uri, request_id)


def _json(status: int, data: Any, *, cache_s: int = 0) -> Response:
    cache = f"public, max-age={cache_s}" if cache_s else "no-store"
    return Response(status, orjson.dumps(data), {"content-type": "application/json", "cache-control": cache})
