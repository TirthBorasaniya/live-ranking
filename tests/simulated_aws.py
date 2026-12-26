"""A simulated AWS on a local port. Terraform and the libraries for tables need a real address to talk to."""

import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

REGION = "us-east-2"


def may_listen() -> bool:
    try:
        socket.create_server(("127.0.0.1", 0)).close()
    except OSError:
        return False
    return True


# On a build server these tests must run. Elsewhere, a sandbox may forbid opening ports.
needs_port = pytest.mark.skipif(
    not may_listen() and "CI" not in os.environ, reason="this environment does not allow local ports"
)


@contextmanager
def simulated_aws() -> Iterator[dict[str, str]]:
    """Start the simulation and return the environment variables that lead every client to it."""
    from moto.server import ThreadedMotoServer

    # Without permission to listen, the server would end silently, and "start" would wait for it for ever.
    socket.create_server(("127.0.0.1", 0)).close()
    server: Any = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        host, port = server.get_host_and_port()
        yield {
            "AWS_ENDPOINT_URL": f"http://{host}:{port}",
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "test",  # pragma: allowlist secret
            "AWS_REGION": REGION,
            "AWS_DEFAULT_REGION": REGION,
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    finally:
        server.stop()
