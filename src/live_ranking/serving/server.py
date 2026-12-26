"""A small web server for this machine, with one thread that answers one request after the other.

It suits a service that only computes. One that waits for something else would hold up all other requests.
"""

import asyncio
import gc
import logging
import multiprocessing
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from multiprocessing.connection import Connection
from typing import Any, Final
from urllib.parse import parse_qsl, urlsplit

import h11

from live_ranking.serving.web import Handler, Request, Response

log = logging.getLogger(__name__)

HOST: Final = "127.0.0.1"
MAX_BODY: Final = 1_000_000


async def start(handler: Handler, port: int = 0) -> asyncio.Server:
    """Answer requests from this machine. Port 0 stands for any free one."""
    return await asyncio.get_running_loop().create_server(lambda: _Connection(handler), HOST, port)


@contextmanager
def in_own_process(build: Callable[..., Handler], *facts: Any) -> Iterator[int]:
    """Run a service in a new process, where ``build`` makes it from ``facts``, and return its port."""
    context = multiprocessing.get_context("spawn")
    ours, theirs = context.Pipe(duplex=False)
    process = context.Process(target=_run, args=(theirs, build, *facts), daemon=True)
    process.start()
    theirs.close()
    try:
        yield ours.recv()
    finally:
        process.terminate()
        process.join()


def _run(ready: Connection, build: Callable[..., Handler], *facts: Any) -> None:
    handler = build(*facts)
    # What a service loads once stays. The garbage collector would look through it again and again.
    gc.freeze()

    async def serve() -> None:
        server = await start(handler)
        ready.send(server.sockets[0].getsockname()[1])
        await server.serve_forever()

    asyncio.run(serve())


class _Connection(asyncio.Protocol):
    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self._http = h11.Connection(h11.SERVER)
        self._head = h11.Request(method="GET", target="/", headers=[("host", HOST)])
        self._body = bytearray()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.Transport)
        self._transport = transport

    def data_received(self, data: bytes) -> None:
        self._http.receive_data(data)
        try:
            while (event := self._http.next_event()) not in (h11.NEED_DATA, h11.PAUSED):
                self._read(event)
        except h11.RemoteProtocolError as error:
            self._answer(Response(error.error_status_hint))

    def _read(self, event: h11.Event | type[h11.NEED_DATA] | type[h11.PAUSED]) -> None:
        if isinstance(event, h11.Request):
            self._head, self._body = event, bytearray()
        elif isinstance(event, h11.Data):
            self._body += event.data
            if len(self._body) > MAX_BODY:
                raise h11.RemoteProtocolError("the body is too long", 413)
        elif isinstance(event, h11.EndOfMessage):
            self._answer(self._handle())

    def _handle(self) -> Response:
        target = urlsplit(self._head.target.decode("ascii"))
        request = Request(
            self._head.method.decode("ascii"),
            target.path,
            dict(parse_qsl(target.query)),
            {name.decode("ascii"): value.decode("latin-1") for name, value in self._head.headers},
            bytes(self._body),
        )
        try:
            return self._handler(request)
        except Exception:
            log.exception("a request failed", extra={"path": request.path})
            return Response(500)

    def _answer(self, response: Response) -> None:
        headers = [*response.headers.items(), ("content-length", str(len(response.body)))]
        parts = (
            h11.Response(status_code=response.status, headers=headers),
            h11.Data(data=response.body),
            h11.EndOfMessage(),
        )
        self._transport.write(b"".join(self._http.send(part) or b"" for part in parts))
        if self._http.our_state is h11.DONE:
            self._http.start_next_cycle()
        else:
            self._transport.close()
