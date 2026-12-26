"""Finds out which Bluesky account a request was made for.

Bluesky attaches a short-lived token that the reader's own server signed with the reader's key. The public
half of that key is in the public directory of accounts.
"""

import base64
import binascii
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

import httpx
import orjson
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    SECP256K1,
    SECP256R1,
    EllipticCurvePublicKey,
)
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256

log = logging.getLogger(__name__)

DIRECTORY: Final = "https://plc.directory"
# Only accounts in the public directory. The other kind, did:web, names a host for this service to call, and
# anyone could name any host.
ACCOUNT: Final = re.compile(r"did:plc:[a-z2-7]{24}")
MAX_TOKEN: Final = 4_000
# Tokens are valid for about a minute. The margin allows for clocks that disagree.
CLOCK_MARGIN_S: Final = 30
MAX_LIFETIME_S: Final = 3_600
KEY_LIFETIME_S: Final = 3_600.0
# A key that was just fetched is not fetched again because of a bad signature.
KEY_FRESH_S: Final = 60.0
MAX_KEYS: Final = 5_000

_BASE58: Final = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"  # pragma: allowlist secret
_CURVES: Final = {b"\xe7\x01": ("ES256K", SECP256K1()), b"\x80\x24": ("ES256", SECP256R1())}


class Unverified(Exception):
    """The request does not prove which account it was made for."""


@dataclass(frozen=True, slots=True)
class Key:
    algorithm: str
    public: EllipticCurvePublicKey


class Directory:
    """Looks up the current key of an account and remembers it for a while."""

    def __init__(
        self, *, transport: httpx.BaseTransport | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._http = httpx.Client(
            base_url=DIRECTORY, timeout=httpx.Timeout(1.5, connect=1.0), transport=transport
        )
        self._clock = clock
        self._keys: dict[str, tuple[float, Key]] = {}

    def key(self, did: str, *, replaced: bool = False) -> Key | None:
        """Return the key of an account. With ``replaced``, return None unless there is a newer one."""
        now = self._clock()
        fetched_at, known = self._keys.get(did, (float("-inf"), None))
        age = now - fetched_at
        if known and not replaced and age < KEY_LIFETIME_S:
            return known
        if known and replaced and age < KEY_FRESH_S:
            return None
        try:
            response = self._http.get(f"/{did}")
            response.raise_for_status()
            key = _signing_key(did, orjson.loads(response.content))
        except (httpx.HTTPError, orjson.JSONDecodeError) as error:
            raise Unverified(f"the account directory did not answer: {type(error).__name__}") from error
        if len(self._keys) >= MAX_KEYS:
            self._keys.pop(next(iter(self._keys)))
        self._keys[did] = now, key
        return None if replaced and known and known.public == key.public else key


def verify(token: str, *, audience: str, method: str, directory: Directory, now: float) -> str:
    """Return the account that the token was issued for, or raise Unverified."""
    if len(token) > MAX_TOKEN:
        raise Unverified("the token is too long")
    try:
        signed, _, signature = token.rpartition(".")
        head, _, claims = signed.partition(".")
        header, payload = _json(head), _json(claims)
        raw = _decoded(signature)
    except (ValueError, binascii.Error) as error:
        raise Unverified("the token is not well formed") from error
    if header.get("typ") in ("at+jwt", "refresh+jwt", "dpop+jwt"):
        raise Unverified("this kind of token is not meant for services")
    account, expires = payload.get("iss"), payload.get("exp")
    if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
        raise Unverified("the token is not from an account in the directory")
    if payload.get("aud") != audience:
        raise Unverified("the token is for another service")
    if payload.get("lxm") != method:
        raise Unverified("the token is for another request")
    if not isinstance(expires, int) or not now - CLOCK_MARGIN_S < expires < now + MAX_LIFETIME_S:
        raise Unverified("the token has expired")
    key = directory.key(account)
    if key is None or not _signed_by(key, header.get("alg"), signed, raw):
        # Accounts can change their key. One more look also covers a key that changed a moment ago.
        key = directory.key(account, replaced=True)
        if key is None or not _signed_by(key, header.get("alg"), signed, raw):
            raise Unverified("the signature does not match")
    return account


def _signed_by(key: Key, algorithm: Any, signed: str, raw: bytes) -> bool:
    if algorithm != key.algorithm or len(raw) != 64:
        return False
    signature = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
    try:
        key.public.verify(signature, signed.encode(), ECDSA(SHA256()))
    except InvalidSignature:
        return False
    return True


def _signing_key(did: str, document: Any) -> Key:
    """Read the key that signs for an account from its directory entry."""
    methods = document.get("verificationMethod") if isinstance(document, dict) else None
    for method in methods if isinstance(methods, list) else []:
        if (
            isinstance(method, dict)
            and method.get("type") == "Multikey"
            and method.get("id") in ("#atproto", f"{did}#atproto")
            and isinstance(encoded := method.get("publicKeyMultibase"), str)
        ):
            try:
                data = _base58(encoded.removeprefix("z"))
                algorithm, curve = _CURVES[data[:2]]
                return Key(algorithm, EllipticCurvePublicKey.from_encoded_point(curve, data[2:]))
            except (KeyError, ValueError) as error:
                raise Unverified("the account has a key of an unknown kind") from error
    raise Unverified("the account has no key")


def _base58(text: str) -> bytes:
    value = 0
    for char in text:
        value = value * 58 + _BASE58.index(char)
    return value.to_bytes((value.bit_length() + 7) // 8)


def _decoded(part: str) -> bytes:
    return base64.b64decode(part + "=" * (-len(part) % 4), altchars=b"-_", validate=True)


def _json(part: str) -> dict[str, Any]:
    found = orjson.loads(_decoded(part))
    if not isinstance(found, dict):
        raise ValueError("not an object")
    return found
