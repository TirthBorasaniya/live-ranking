"""The local server against raw HTTP, and the load generator against servers whose speed is known."""

import asyncio
import math
import socket
import time
from collections.abc import Callable, Sequence
from contextlib import suppress

import numpy as np
import pytest

from live_ranking.serving import load, server
from live_ranking.serving.load import Failed, Times, message
from live_ranking.serving.web import Handler, Request, Response


def echo(request: Request) -> Response:
    if request.path == "/broken":
        raise RuntimeError("made to fail")
    text = f"{request.method} {request.path} {dict(request.query)} {request.headers.get('x-test')} ".encode()
    return Response(200, text + request.body, {"x-answer": "yes"})


def exchange(handler: Handler, *parts: bytes, threads: int = 0) -> bytes:
    """Send bytes in several parts over one connection, and return everything that comes back."""

    async def talk() -> bytes:
        async with await server.start(handler, threads=threads) as listening:
            reader, writer = await asyncio.open_connection(*listening.sockets[0].getsockname())
            for part in parts:
                writer.write(part)
                await writer.drain()
                await asyncio.sleep(0.01)
            with suppress(OSError):  # the server may have closed the connection already
                writer.write_eof()
            answer = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            return answer

    return asyncio.run(talk())


@pytest.mark.parametrize("threads", [0, 3])
def test_a_connection_answers_one_request_after_the_other(threads: int) -> None:
    get = b"GET /a?b=c%20d HTTP/1.1\r\nHost: x\r\nX-Test: 1\r\n\r\n"
    post = message("/d", b'{"e": 1}')
    answers = exchange(echo, get + post[:30], post[30:-2], post[-2:] + get, threads=threads)
    assert answers.count(b"HTTP/1.1 200") == 3
    assert answers.count(b"GET /a {'b': 'c d'} 1 ") == 2
    assert b"x-answer: yes" in answers
    assert b'POST /d {} None {"e": 1}' in answers


@pytest.mark.parametrize("threads", [0, 3])
def test_a_failure_costs_only_its_own_request(threads: int) -> None:
    answers = exchange(echo, message("/broken", b""), message("/fine", b"x"), threads=threads)
    assert answers.count(b"HTTP/1.1 500") == answers.count(b"HTTP/1.1 200") == 1


def test_what_is_no_proper_request_ends_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    fine = message("/fine", b"")
    assert exchange(echo, b"nonsense\r\n\r\n", fine).count(b"HTTP/1.1") == 1
    monkeypatch.setattr(server, "MAX_BODY", 10)
    assert exchange(echo, message("/long", b"x" * 11), fine).startswith(b"HTTP/1.1 413")
    assert exchange(echo, message("/long", b"x" * 10)).startswith(b"HTTP/1.1 200")


def waiting(request: Request) -> Response:
    """Answer after as many hundredths of a second as the path says."""
    time.sleep(int(request.path[1:]) / 100)
    return Response(200, request.path.encode() + b" ")


def test_with_threads_a_slow_answer_does_not_hold_up_the_others() -> None:
    async def ask(address: tuple[str, int], *hundredths: int) -> tuple[float, bytes]:
        reader, writer = await asyncio.open_connection(*address)
        began = time.monotonic()
        writer.write(b"".join(message(f"/{each}", b"") for each in hundredths))
        answers = b""
        while answers.count(b"HTTP/1.1 200") < len(hundredths) or not answers.endswith(b" "):
            answers += await reader.read(10_000)
        writer.close()
        return time.monotonic() - began, answers

    async def all_at_once() -> list[tuple[float, bytes]]:
        async with await server.start(waiting, threads=4) as listening:
            address = listening.sockets[0].getsockname()
            _, writer = await asyncio.open_connection(*address)
            writer.write(message("/20", b""))
            writer.close()  # this one does not wait for its answer
            return list(await asyncio.gather(ask(address, 60), ask(address, 1), ask(address, 10, 1)))

    slow, quick, both = asyncio.run(all_at_once())
    assert quick[0] < 0.5 < slow[0]
    assert both[1].index(b"/10 ") < both[1].index(b"/1 "), "one connection gets its answers in order"


def test_only_this_machine_is_answered() -> None:
    async def address() -> str:
        async with await server.start(echo) as listening:
            return str(listening.sockets[0].getsockname()[0])

    assert asyncio.run(address()) == "127.0.0.1"


@pytest.fixture(autouse=True)
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """The machine that runs the tests may be busy."""
    monkeypatch.setattr(load, "LATE_S", math.inf)


def slow(seconds: float) -> Handler:
    def handle(request: Request) -> Response:
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            pass
        return Response(200, request.body)

    return handle


def quick() -> Handler:
    return echo


def hold(
    port: int, count: int, rate: float, follow: Callable[[int, int, bytes], Sequence[bytes]] | None = None
) -> Times:
    return asyncio.run(load.send(port, [message("/n", b"%d" % n) for n in range(count)], rate, follow))


def test_waiting_for_a_slow_server_counts() -> None:
    """Every answer takes 10 ms, and requests come twice as fast. The last ones wait behind half of all."""
    with server.in_own_process(slow, 0.01) as port:
        hurried, relaxed = hold(port, 200, 200), hold(port, 40, 20)
    assert min(hurried.answered.min(), relaxed.answered.min()) >= 0.01
    assert hurried.lasted >= 2
    assert hurried.answered[-20:].mean() > 0.5
    assert np.median(relaxed.answered) < 0.5 * hurried.answered[-20:].mean()
    assert relaxed.lasted > 1, "the rate does not depend on the answers"


def test_what_follows_an_answer_is_sent_but_not_measured() -> None:
    answers: dict[int, bytes] = {}

    def follow(number: int, status: int, body: bytes) -> list[bytes]:
        assert status == 200
        answers[number] = body
        return [message("/more", b"")] * (number % 3)

    with server.in_own_process(quick) as port:
        times = hold(port, 300, 2000, follow)
    assert len(times.answered) == len(answers) == 300
    assert all(answers[number].endswith(b" %d" % number) for number in answers), "answers were mixed up"
    assert (times.answered >= times.ready).all()
    assert (times.ready > -0.001).all()


def test_a_sender_that_falls_behind_measures_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def follow(number: int, status: int, body: bytes) -> list[bytes]:
        time.sleep(0.02)
        return []

    monkeypatch.setattr(load, "LATE_S", 0.005)
    with server.in_own_process(quick) as port, pytest.raises(load.Disturbed, match="too busy"):
        hold(port, 100, 200, follow)


def test_waiting_for_the_server_does_not_count_as_late(monkeypatch: pytest.MonkeyPatch) -> None:
    """The only connection waits for a slow server. The next requests are ready, and wait for those before."""
    monkeypatch.setattr(load, "CONNECTIONS", 1)
    with server.in_own_process(slow, 0.01) as port:
        times = hold(port, 50, 1000)
    assert np.median(times.answered - times.ready) > 0.1


def test_a_server_that_ends_is_noticed() -> None:
    with server.in_own_process(quick) as port:
        pass
    with pytest.raises(OSError, match="Connect"):
        hold(port, 1, 10)

    async def leave() -> None:
        """A server that closes every connection after the first bytes."""
        listening = await asyncio.start_server(lambda _, writer: writer.close(), "127.0.0.1", 0)
        async with listening:
            await load.send(listening.sockets[0].getsockname()[1], [message("/", b"")] * 5, 100)

    with pytest.raises(Failed):
        asyncio.run(leave())


def test_a_free_port_is_taken() -> None:
    with server.in_own_process(quick) as one, server.in_own_process(quick) as two:
        assert one != two
        with socket.create_connection(("127.0.0.1", one), timeout=5):
            pass
