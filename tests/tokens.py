"""Readers with real keys, and the tokens that their servers would sign for them."""

import base64
import json
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    SECP256K1,
    SECP256R1,
    EllipticCurve,
    generate_private_key,
)
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from live_ranking.feed.identity import Directory

BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"  # pragma: allowlist secret
PREFIX = {"secp256k1": b"\xe7\x01", "secp256r1": b"\x80\x24"}
ALGORITHM = {"secp256k1": "ES256K", "secp256r1": "ES256"}


def base58(data: bytes) -> str:
    value, text = int.from_bytes(data), ""
    while value:
        value, digit = divmod(value, 58)
        text = BASE58[digit] + text
    return text


def encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Reader:
    """One account. ``did`` is synthetic."""

    def __init__(self, name: str = "a", curve: EllipticCurve | None = None) -> None:
        self.did = f"did:plc:{name * 24}"
        self.new_key(curve or SECP256K1())

    def new_key(self, curve: EllipticCurve) -> None:
        self.key = generate_private_key(curve)

    @property
    def document(self) -> dict[str, Any]:
        point = self.key.public_key().public_bytes(Encoding.X962, PublicFormat.CompressedPoint)
        method = {
            "id": f"{self.did}#atproto",
            "type": "Multikey",
            "controller": self.did,
            "publicKeyMultibase": "z" + base58(PREFIX[self.key.curve.name] + point),
        }
        return {"id": self.did, "verificationMethod": [method], "service": []}

    def token(self, audience: str, method: str, expires: float, **changes: Any) -> str:
        """Sign a token. ``changes`` replace claims, or the header if they start with "header_"."""
        header: dict[str, Any] = {"typ": "JWT", "alg": ALGORITHM[self.key.curve.name]}
        claims: dict[str, Any] = {"iss": self.did, "aud": audience, "lxm": method, "exp": int(expires)}
        header |= {
            name.removeprefix("header_"): v for name, v in changes.items() if name.startswith("header_")
        }
        claims |= {name: value for name, value in changes.items() if not name.startswith("header_")}
        signed = ".".join(encoded(json.dumps(part).encode()) for part in (header, claims))
        r, s = decode_dss_signature(self.key.sign(signed.encode(), ECDSA(SHA256())))
        return f"{signed}.{encoded(r.to_bytes(32) + s.to_bytes(32))}"


class FakeDirectory:
    """The public directory of accounts, with a few readers in it."""

    def __init__(self, *readers: Reader) -> None:
        self.readers = {reader.did: reader for reader in readers}
        self.asked: list[str] = []
        self.down = False
        self.now = 0.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        did = request.url.path.removeprefix("/")
        self.asked.append(did)
        if self.down:
            raise httpx.ConnectTimeout("no answer")
        reader = self.readers.get(did)
        return httpx.Response(200, json=reader.document) if reader else httpx.Response(404, json={})

    def directory(self) -> Directory:
        return Directory(transport=httpx.MockTransport(self), clock=lambda: self.now)


BOTH_CURVES = (SECP256K1(), SECP256R1())
