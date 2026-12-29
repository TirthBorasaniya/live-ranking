"""Measures how long a reader waits for the personal feed, and what happens when the ranker stops.

Three processes take part, as on servers: the ranker, the feed function, and this one, which sends what
Bluesky sends for its readers. A stored day fills the memory. It is moved to the present, and the live stream
goes on from there. Bluesky checks every post. Only the directory of accounts is a stand-in, because nobody
else can sign for them.
"""

import asyncio
import base64
import os
import shutil
import socket
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode

import httpx
import numpy as np
import orjson
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    SECP256K1,
    EllipticCurvePublicKey,
    generate_private_key,
)
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from live_ranking.events import to_us
from live_ranking.feed import local, popular
from live_ranking.feed.about import PERSONAL_KEY
from live_ranking.feed.check import PostCheck
from live_ranking.feed.history import FOLDER as READING
from live_ranking.feed.identity import ACCOUNT, Directory, Key
from live_ranking.feed.lists import Entry, compose, publish
from live_ranking.feed.publish import COLLECTION
from live_ranking.feed.service import SKELETON
from live_ranking.live import copies, running
from live_ranking.live.check import spread
from live_ranking.live.replay import Stream, replay
from live_ranking.live.service import CHECK_S, STATUS
from live_ranking.live.state import HOURS, State
from live_ranking.live.teaching import FILE
from live_ranking.objects import Folder
from live_ranking.ranking.events import NEVER
from live_ranking.ranking.protocol import DAY, HOUR_US, SETTINGS_DAY
from live_ranking.serving.load import send
from live_ranking.serving.server import HOST, in_own_process
from live_ranking.serving.web import Handler
from live_ranking.sources.live import HOSTS, LiveSource
from live_ranking.storage.store import HOUR, Store, floor_hour

# How many readers open the feed while the ranker runs, and how many while it is down and after it is back.
READERS: Final = 300
OTHERS: Final = 60
PER_SECOND: Final = 2.0
GOAL_S: Final = 1.0
# The time that the public directory took for most answers when it was asked for some accounts.
DIRECTORY_S: Final = 0.05
# The answers take a good part of a second, so some milliseconds of delay at the sender do not matter.
_LATE_S: Final = 0.05
_FUNCTIONS: Final = 16
_PUBLISHER: Final = "did:plc:" + 24 * "a"
_READER_KEY: Final = b"only for the files of this measurement"


def measure(store: Store, folder: Path, ranker: Callable[[str], Handler] | None = None) -> dict[str, Any]:
    """Let readers open the feed. ``folder`` has the model, and ``ranker`` makes the service of the ranker."""
    signer, now = _Signer(), datetime.now(UTC)
    with tempfile.TemporaryDirectory() as place:
        home, files = Path(place, "ranker"), Folder(Path(place, "feed"))
        home.mkdir()
        shutil.copy(folder / FILE, home)
        last = SETTINGS_DAY + DAY - HOUR
        copies.save(_moved(store, last, now), home / running.COPY)
        entries = (Entry(post.uri, post.score, post.languages) for post in popular.candidates(store, last))
        publish(files, compose(floor_hour(now), popular.ALGORITHM, entries))
        readers = _readers(store, last, READERS + 2 * OTHERS)
        port = _free_port()
        rank = partial(in_own_process, ranker or _ranker, str(home), port=port, threads=running.THREADS)
        with in_own_process(
            _feed_function, str(files.root), port, signer.public, threads=_FUNCTIONS
        ) as function:
            visit = partial(_visits, function, files, signer)
            began = time.perf_counter()
            with rank():
                first_start_s = time.perf_counter() - began
                running_ = visit(readers[:READERS])
                status = httpx.get(f"http://{HOST}:{port}{STATUS}").json()
            stopped = visit(readers[READERS:-OTHERS])
            began = time.perf_counter()
            with rank():
                restart_s = time.perf_counter() - began
                back = visit(readers[-OTHERS:])
    return {
        "day_in_memory": SETTINGS_DAY.date().isoformat(),
        "visits_per_second": PER_SECOND,
        "processes_waiting_for_a_processor": os.getloadavg()[0],
        "ranker": {"seconds_to_start": first_start_s, **status},
        "while_it_runs": running_,
        "while_it_is_stopped": stopped,
        "after_a_restart": {"seconds_to_restart": restart_s, **back},
    }


def _ranker(home: str) -> Handler:
    check = PostCheck(patience_s=CHECK_S, attempts=1)
    service, *_ = running.start(Path(home), LiveSource(HOSTS[0]), check, look_back_us=HOUR_US)
    return service.handle


def _feed_function(folder: str, ranker: int, key: bytes) -> Handler:
    service = local.service(
        Folder(Path(folder)),
        _READER_KEY,
        publisher=_PUBLISHER,
        contact="nobody.test",
        ranker=f"http://{HOST}:{ranker}",
        directory=_OneKey(key),
    )
    return service.handle


class _OneKey(Directory):
    """Says that every account has the same key, and takes as long for it as the real directory."""

    def __init__(self, public: bytes) -> None:
        super().__init__()
        self._key = Key("ES256K", EllipticCurvePublicKey.from_encoded_point(SECP256K1(), public))

    def key(self, did: str, *, replaced: bool = False) -> Key:
        time.sleep(DIRECTORY_S)
        return self._key


class _Signer:
    """Signs requests for any account with one key."""

    def __init__(self) -> None:
        self._key = generate_private_key(SECP256K1())
        self.public = self._key.public_key().public_bytes(Encoding.X962, PublicFormat.CompressedPoint)

    def token(self, account: str) -> str:
        claims = {"iss": account, "aud": "did:web:localhost", "lxm": SKELETON, "exp": int(time.time()) + 1800}
        head, body = (_encoded(orjson.dumps(part)) for part in ({"typ": "JWT", "alg": "ES256K"}, claims))
        r, s = decode_dss_signature(self._key.sign(f"{head}.{body}".encode(), ECDSA(SHA256())))
        return f"{head}.{body}.{_encoded(r.to_bytes(32) + s.to_bytes(32))}"


def _encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _moved(store: Store, last: datetime, now: datetime) -> State:
    """Return a state with the day before the end of an hour, as if it were the day before now."""
    state = State()
    end_us = to_us(last + (now - floor_hour(now)))
    Stream(state, replay(store, last - HOUR * HOURS, last + HOUR)).until(end_us)
    by_us = to_us(floor_hour(now)) - to_us(last)
    for part in (*state.likes.parts, *state.reposts.parts):
        part.begin_us += by_us
        part.gone_us += by_us
    for written in state.posts.parts:
        written.begin_us += by_us
        written.until_us[written.until_us != NEVER] += by_us
    state.known_us += by_us
    return state


def _readers(store: Store, before: datetime, count: int) -> list[str]:
    """Draw accounts that liked something in the last hours before a moment."""
    likes = store.snapshot("likes", before - 3 * HOUR, before).scan(before - 3 * HOUR, before, ("did",))
    names = sorted(name for name in likes.read_all()["did"].unique().to_pylist() if ACCOUNT.fullmatch(name))
    drawn: list[str] = np.random.default_rng(1).permutation(names)[:count].tolist()
    return drawn


def _free_port() -> int:
    with socket.socket() as opened:
        opened.bind((HOST, 0))
        return int(opened.getsockname()[1])


def _visits(function: int, files: Folder, signer: _Signer, readers: Sequence[str]) -> dict[str, Any]:
    """Let each reader open the feed, and look at the next page. Only the first page is measured."""
    feed = f"at://{_PUBLISHER}/{COLLECTION}/{PERSONAL_KEY}"

    def request(reader: str, **more: str) -> bytes:
        query = urlencode({"feed": feed, "limit": "30", **more})
        head = f"GET /xrpc/{SKELETON}?{query} HTTP/1.1\r\nHost: {HOST}\r\nAccept-Language: en\r\n"
        return f"{head}Authorization: Bearer {signer.token(reader)}\r\n\r\n".encode()

    def follow(number: int, status: int, body: bytes) -> list[bytes]:
        if status != 200:
            raise RuntimeError(f"the feed function answered with {status}")
        cursor = orjson.loads(body).get("cursor")
        return [request(readers[number], cursor=cursor)] if cursor else []

    before = _log(files)
    requests = [request(reader) for reader in readers]
    times = asyncio.run(send(function, requests, PER_SECOND, follow, late_s=_LATE_S))
    new = [entry for key, entry in _log(files).items() if key not in before]
    lists = [entry for entry in new if "as_of" in entry]
    instead = Counter(entry["reason"] for entry in new if entry.get("reason") not in (None, "reads on"))
    behind = [datetime.fromisoformat(each["at"]) - datetime.fromisoformat(each["as_of"]) for each in lists]
    return {
        "visits": len(readers),
        "with_a_list_of_their_own": len(lists),
        "with_popular_posts": dict(instead),
        "answer": spread(times.answered),
        "within_a_second": float((times.answered <= GOAL_S).mean()),
        **({"data_behind": spread([each / timedelta(seconds=1) for each in behind])} if behind else {}),
    }


def _log(files: Folder) -> dict[str, dict[str, Any]]:
    """Return what the feed function wrote down, by the name of the file."""
    found = (item.key for item in files.items(READING))
    return {key: orjson.loads(files.read(key) or b"{}") for key in found}
