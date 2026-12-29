"""Sends requests at a given rate, and measures how long the answers take.

The requests come at random moments, as from many independent clients, whether or not earlier ones were
answered. Time counts from the planned moment. If the server falls behind, the time that requests wait for it
is therefore part of the result. If this process falls behind, there is no result: other programs need the
processor, or the rate is too high for one sender.
"""

import asyncio
import gc
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final

import numpy as np

from live_ranking.learning.facts import Floats
from live_ranking.serving.server import HOST

CONNECTIONS: Final = 32
_PATIENCE_S: Final = 30.0
# A sleep can end this much too late, so the last part of the time to a request is spent awake.
_AWAKE_S: Final = 0.002
# 99% of the requests must be ready to be sent this soon after their planned moment.
LATE_S: Final = 0.001
_END: Final = b"\r\n\r\n"

# Gets the number of a request, the status and the body of its answer. Returns what to send next, which is not
# measured.
Follow = Callable[[int, int, bytes], Sequence[bytes]]


@dataclass(frozen=True, slots=True)
class Times:
    """Seconds for each request: from its planned moment to its answer, and until this process got to it."""

    answered: Floats
    ready: Floats
    lasted: float


class Failed(Exception):
    """The server closed a connection, or did not answer in time."""


class Disturbed(Failed):
    """This process could not send in time, so nothing is known about the server."""


@contextmanager
def undisturbed() -> Iterator[None]:
    """Let the garbage collector ignore what is there already.

    Looking through a large log takes it tens of milliseconds, which would seem to be the time of the service.
    """
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()


def message(path: str, body: bytes) -> bytes:
    head = f"POST {path} HTTP/1.1\r\nHost: {HOST}\r\nContent-Type: application/json\r\n"
    return f"{head}Content-Length: {len(body)}\r\n\r\n".encode() + body


async def send(
    port: int,
    requests: Sequence[bytes],
    rate: float,
    follow: Follow | None = None,
    *,
    seed: int = 1,
    late_s: float | None = None,
) -> Times:
    """Send all requests at ``rate`` per second on average, and wait for the answers.

    Raises ``Disturbed`` if this process could not keep up with the plan: if 1% of the requests were later
    than ``late_s``, which is LATE_S unless the answers take much longer than that.
    """
    loop, done = asyncio.get_running_loop(), asyncio.Event()
    desk = _Desk(len(requests), follow, done)
    for _ in range(CONNECTIONS):
        await loop.create_connection(lambda: _Connection(desk), HOST, port)
    planned = np.cumsum(np.random.default_rng(seed).exponential(1 / rate, len(requests)))
    start = time.perf_counter() + 0.05
    desk.planned = (start + planned).tolist()
    try:
        with undisturbed():
            for number, request in enumerate(requests):
                while (left := desk.planned[number] - time.perf_counter()) > 0:
                    await asyncio.sleep(max(left - _AWAKE_S, 0))
                desk.send(number, request)
            async with asyncio.timeout(_PATIENCE_S):
                await done.wait()
    except TimeoutError:
        raise Failed("the server did not answer all requests") from None
    finally:
        desk.close()
    if desk.problem:
        raise Failed(desk.problem)
    moments = np.array(desk.planned)
    ready = np.array(desk.ready) - moments
    if (late := float(np.quantile(ready, 0.99))) > (LATE_S if late_s is None else late_s):
        raise Disturbed(
            f"1% of the requests were sent over {late * 1000:.1f} ms late: the machine is too busy"
        )
    return Times(np.array(desk.answered) - moments, ready, max(desk.answered) - start)


class _Desk:
    """Hands requests to connections that are free. If none is, they wait in their order."""

    def __init__(self, count: int, follow: Follow | None, done: asyncio.Event) -> None:
        self.planned: list[float] = []
        self.ready, self.answered = [0.0] * count, [0.0] * count
        self.problem = ""
        self._follow, self._done, self._open = follow, done, count
        self._free: list[_Connection] = []
        self._all: list[_Connection] = []
        self._waiting: deque[tuple[int, bytes]] = deque()

    def join(self, connection: "_Connection") -> None:
        self._all.append(connection)
        self._free.append(connection)

    def send(self, number: int, request: bytes) -> None:
        self.ready[number] = time.perf_counter()
        self._waiting.append((number, request))
        if self._free:
            self._next(self._free.pop())

    def answer(self, connection: "_Connection", status: int, body: bytes) -> None:
        """Note the moment of an answer, and use the connection for what comes next."""
        now = time.perf_counter()
        if (number := connection.number) is not None:
            self.answered[number] = now
            connection.more.extend(self._follow(number, status, body) if self._follow else ())
        if connection.more:
            connection.send(None, connection.more.popleft())
        elif self._waiting:
            self._next(connection)
        else:
            self._free.append(connection)
        if number is not None:
            self._open -= 1
            if not self._open:
                self._done.set()

    def lost(self) -> None:
        self.problem = self.problem or "the server closed a connection"
        self._done.set()

    def close(self) -> None:
        for connection in self._all:
            connection.close()

    def _next(self, connection: "_Connection") -> None:
        connection.send(*self._waiting.popleft())


class _Connection(asyncio.Protocol):
    """Sends one request at a time. Reads only answers that name their length."""

    def __init__(self, desk: _Desk) -> None:
        self.number: int | None = None
        self.more: deque[bytes] = deque()
        self._desk, self._received, self._closing = desk, b"", False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.Transport)
        self._transport = transport
        self._desk.join(self)

    def send(self, number: int | None, request: bytes) -> None:
        self.number = number
        self._transport.write(request)

    def data_received(self, data: bytes) -> None:
        self._received += data
        head, end, rest = self._received.partition(_END)
        if not end:
            return
        lines = head.lower().split(b"\r\n")
        length = next(int(line[15:]) for line in lines if line.startswith(b"content-length:"))
        if len(rest) >= length:
            self._received = rest[length:]
            self._desk.answer(self, int(lines[0].split()[1]), rest[:length])

    def connection_lost(self, exc: Exception | None) -> None:
        if not self._closing:
            self._desk.lost()

    def close(self) -> None:
        self._closing = True
        self._transport.close()
