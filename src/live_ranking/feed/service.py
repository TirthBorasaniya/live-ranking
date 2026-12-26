"""Answers the requests of a Bluesky feed generator. Knows nothing about the web server in front of it."""

import logging
import re
import secrets
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import orjson

from live_ranking.feed.history import History, Reaction, Shown
from live_ranking.feed.identity import Directory, Unverified, verify
from live_ranking.feed.lists import VERSION, Entry, Lists, NoList
from live_ranking.feed.privacy import privacy_page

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


@dataclass(frozen=True, slots=True)
class Request:
    """``headers`` have lower-case names."""

    method: str
    path: str
    query: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


class Refused(Exception):
    """An error in the form that Bluesky's servers pass on to the reader's app."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error


class FeedService:
    """One feed. Everyone gets the same ranking, so a reader only has to be known for the log."""

    def __init__(
        self,
        *,
        hostname: str,
        feed_uri: str,
        contact: str,
        lists: Lists,
        history: History,
        directory: Directory,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.did = f"did:web:{hostname}"
        self.origin = f"https://{hostname}"
        self.feed_uri = feed_uri
        self._contact = contact
        self.lists = lists
        self._history = history
        self._directory = directory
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
        return _json(200, {"did": self.did, "feeds": [{"uri": self.feed_uri}], "links": links}, cache_s=3600)

    def _privacy(self, _: Request) -> Response:
        headers = {"content-type": "text/html; charset=utf-8", "cache-control": "public, max-age=3600"}
        return Response(200, privacy_page(self._contact).encode(), headers)

    def _skeleton(self, request: Request) -> Response:
        if request.query.get("feed") != self.feed_uri:
            raise Refused(400, "UnknownFeed", "this service does not have that feed")
        limit = _limit(request.query.get("limit"))
        version, start = _cursor(request.query.get("cursor"))
        ranked = self.lists.of_visit(version)
        languages = _languages(request.headers.get("accept-language", ""))
        page, following = ranked.page(languages, start, limit)
        request_id = secrets.token_hex(16)
        # Apps ask for a single post every minute to learn whether there are new ones. Nobody sees that one.
        if limit > 1 and page:
            self._log_page(
                request, request_id, Shown(ranked.version, ranked.algorithm, languages, _posts(page))
            )
        answer: dict[str, Any] = {"feed": [{"post": entry.uri} for _, entry in page], "reqId": request_id}
        if following is not None:
            answer["cursor"] = f"{ranked.version}:{following}"
        return _json(200, answer)

    def _log_page(self, request: Request, request_id: str, page: Shown) -> None:
        """Record the page. The feed is shown even if that fails, and the failure is reported."""
        try:
            reader = self._reader(request, SKELETON)
        except Unverified as error:
            log.info("page not logged", extra={"reason": str(error)})
            return
        try:
            self._history.shown(reader, self._time(), request_id, page)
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


def _cursor(text: str | None) -> tuple[str | None, int]:
    """Read "<list version>:<rank>", as given out with the page before."""
    if not text:
        return None, 0
    version, _, rank = text.partition(":")
    if not VERSION.fullmatch(version) or not rank.isascii() or not rank.isdigit() or len(rank) > 6:
        raise Refused(400, "InvalidRequest", "this cursor is not from this feed")
    return version, int(rank)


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
