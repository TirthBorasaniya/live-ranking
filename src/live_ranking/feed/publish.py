"""Announces the feed on Bluesky, or withdraws it. Runs on the operator's computer, never on the server.

The feed is a record in the operator's account that names the service behind it. Its address stays the same
when the service moves, so subscribers keep the feed.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

import httpx

from live_ranking.feed.about import DESCRIPTION, NAME, RECORD_KEY
from live_ranking.feed.service import DESCRIBE, SKELETON

PDS: Final = "https://bsky.social"
COLLECTION: Final = "app.bsky.feed.generator"


class NotPublished(Exception):
    """Nothing was changed on Bluesky."""


class Account:
    """The operator's Bluesky account, opened with an app password."""

    def __init__(self, handle: str, password: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self.handle = handle
        # The feed service gets a client of its own. It has no business with the account's authorization.
        self._http = httpx.Client(timeout=20, transport=transport)
        self._service = httpx.Client(timeout=20, transport=transport)
        session = self._call("com.atproto.server.createSession", {"identifier": handle, "password": password})
        self.did = str(session["did"])
        self._http.headers["Authorization"] = f"Bearer {session['accessJwt']}"

    def close(self) -> None:
        self._http.close()
        self._service.close()

    @property
    def feed_uri(self) -> str:
        return f"at://{self.did}/{COLLECTION}/{RECORD_KEY}"

    def publish(self, hostname: str) -> str:
        """Point the feed to the service at ``hostname`` and return its web address.

        The service is asked for posts first, so that readers never open a feed that does not work.
        """
        self._check(hostname)
        record = self._record() | {
            "$type": COLLECTION,
            "did": f"did:web:{hostname}",
            "displayName": NAME,
            "description": DESCRIPTION.format(privacy=f"https://{hostname}/privacy"),
            "acceptsInteractions": True,
        }
        record.setdefault("createdAt", datetime.now(UTC).isoformat(timespec="milliseconds"))
        self._call("com.atproto.repo.putRecord", self._address() | {"record": record})
        return f"https://bsky.app/profile/{self.handle}/feed/{RECORD_KEY}"

    def withdraw(self) -> None:
        """Remove the feed. Readers who pinned it see that it is gone."""
        self._call("com.atproto.repo.deleteRecord", self._address())

    def _address(self) -> dict[str, str]:
        return {"repo": self.did, "collection": COLLECTION, "rkey": RECORD_KEY}

    def _record(self) -> dict[str, Any]:
        """Return the record as it is now, so that its picture and creation date survive an update."""
        response = self._http.get(f"{PDS}/xrpc/com.atproto.repo.getRecord", params=self._address())
        if response.status_code == 400:
            return {}
        return dict(response.raise_for_status().json()["value"])

    def _call(self, method: str, body: Mapping[str, Any]) -> dict[str, Any]:
        response = self._http.post(f"{PDS}/xrpc/{method}", json=body)
        if response.is_error:
            is_json = "json" in response.headers.get("content-type", "")
            reason = response.json().get("message") if is_json else "no reason given"
            raise NotPublished(f"Bluesky refused {method} (HTTP {response.status_code}): {reason}")
        return dict(response.json()) if response.content else {}

    def _check(self, hostname: str) -> None:
        def ask(path: str, **query: str) -> dict[str, Any]:
            answer = self._service.get(f"https://{hostname}{path}", params=query)
            return dict(answer.raise_for_status().json())

        try:
            identity = ask("/.well-known/did.json")
            about = ask(f"/xrpc/{DESCRIBE}")
            page = ask(f"/xrpc/{SKELETON}", feed=self.feed_uri, limit="10")
        except (httpx.HTTPError, ValueError) as error:
            raise NotPublished(f"the feed service at {hostname} does not work: {error}") from error
        if identity.get("id") != f"did:web:{hostname}":
            raise NotPublished("the feed service has another identity")
        if {"uri": self.feed_uri} not in about.get("feeds", []):
            raise NotPublished(f"the feed service was not set up for the account {self.did}")
        if not page.get("feed"):
            raise NotPublished("the feed service has no posts yet")
