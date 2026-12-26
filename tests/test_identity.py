import json
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ec import SECP256K1, SECP256R1, EllipticCurve

from live_ranking.feed import identity as i
from tests.tokens import BOTH_CURVES, FakeDirectory, Reader, encoded

SERVICE, METHOD, NOW = "did:web:feed.test", "app.bsky.feed.getFeedSkeleton", 1_800_000_000.0


def check(token: str, directory: i.Directory) -> str:
    return i.verify(token, audience=SERVICE, method=METHOD, directory=directory, now=NOW)


@pytest.mark.parametrize("curve", BOTH_CURVES, ids=lambda curve: curve.name)
def test_accepts_a_token_signed_with_the_key_of_the_account(curve: EllipticCurve) -> None:
    reader = Reader(curve=curve)
    accounts = FakeDirectory(reader)
    directory = accounts.directory()
    for _ in range(3):
        assert check(reader.token(SERVICE, METHOD, NOW + 60), directory) == reader.did
    assert accounts.asked == [reader.did], "the key is remembered"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"aud": "did:web:other.test"}, "another service"),
        ({"lxm": "app.bsky.feed.sendInteractions"}, "another request"),
        ({"lxm": None}, "another request"),
        ({"exp": int(NOW) - 31}, "expired"),
        ({"exp": int(NOW) + 7200}, "expired"),
        ({"exp": "tomorrow"}, "expired"),
        ({"iss": "did:web:localhost"}, "not from an account"),
        ({"iss": "did:plc:" + "a" * 24 + "/../admin"}, "not from an account"),
        ({"iss": 7}, "not from an account"),
        ({"header_typ": "at+jwt"}, "not meant for services"),
        ({"header_alg": "none"}, "signature"),
        ({"header_alg": "HS256"}, "signature"),
        ({"header_alg": "ES256"}, "signature"),
    ],
)
def test_refuses_a_token_that_does_not_fit(changes: dict[str, Any], reason: str) -> None:
    reader = Reader()
    with pytest.raises(i.Unverified, match=reason):
        check(reader.token(SERVICE, METHOD, NOW + 60, **changes), FakeDirectory(reader).directory())


def test_refuses_a_token_that_was_changed_or_signed_by_someone_else() -> None:
    reader, other = Reader("a"), Reader("b")
    directory = FakeDirectory(reader, other).directory()
    head, claims, signature = reader.token(SERVICE, METHOD, NOW + 60).split(".")
    of_other = {"iss": other.did, "aud": SERVICE, "lxm": METHOD, "exp": int(NOW) + 60}
    for forged in (
        f"{head}.{encoded(json.dumps(of_other).encode())}.{signature}",
        other.token(SERVICE, METHOD, NOW + 60, iss=reader.did),
        f"{head}.{claims}.{encoded(bytes(64))}",
        f"{head}.{claims}.{signature[:40]}",
    ):
        with pytest.raises(i.Unverified):
            check(forged, directory)


@pytest.mark.parametrize("token", ["", ".", "a.b", "a.b.c", "é.é.é", "e30.W10.AA", "e30.e30.e30", "x" * 5000])
def test_refuses_what_is_not_a_token(token: str) -> None:
    accounts = FakeDirectory()
    with pytest.raises(i.Unverified):
        check(token, accounts.directory())
    assert accounts.asked == []


def test_a_changed_key_is_noticed_at_most_once_a_minute() -> None:
    reader = Reader(curve=SECP256K1())
    accounts = FakeDirectory(reader)
    directory = accounts.directory()
    check(reader.token(SERVICE, METHOD, NOW + 60), directory)
    reader.new_key(SECP256R1())
    token = reader.token(SERVICE, METHOD, NOW + 60)
    accounts.now = 30
    with pytest.raises(i.Unverified):
        check(token, directory)
    assert len(accounts.asked) == 1
    accounts.now = 90
    assert check(token, directory) == reader.did
    assert len(accounts.asked) == 2


def test_keys_are_looked_up_again_after_an_hour_and_only_so_many_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(i, "MAX_KEYS", 2)
    readers = [Reader(name) for name in "abc"]
    accounts = FakeDirectory(*readers)
    directory = accounts.directory()
    for reader in readers:
        check(reader.token(SERVICE, METHOD, NOW + 60), directory)
    assert len(directory._keys) == 2
    accounts.now = 3601
    check(readers[2].token(SERVICE, METHOD, NOW + 60), directory)
    assert accounts.asked[-1] == readers[2].did
    assert len(accounts.asked) == 4


@pytest.mark.parametrize(
    "document",
    [
        {},
        [],
        {"verificationMethod": "none"},
        {"verificationMethod": [{"id": "#atproto", "type": "Multikey", "publicKeyMultibase": "z6Mk0OIl"}]},
        {"verificationMethod": [{"id": "#atproto", "type": "Multikey", "publicKeyMultibase": "zabc"}]},
        {"verificationMethod": [{"id": "#other", "type": "Multikey", "publicKeyMultibase": "zabc"}]},
    ],
)
def test_an_account_without_a_usable_key_is_not_verified(
    document: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader()
    token, accounts = reader.token(SERVICE, METHOD, NOW + 60), FakeDirectory(reader)
    monkeypatch.setattr(Reader, "document", document)
    with pytest.raises(i.Unverified):
        check(token, accounts.directory())


def test_no_answer_from_the_directory_means_not_verified() -> None:
    reader = Reader()
    accounts = FakeDirectory(reader)
    accounts.down = True
    with pytest.raises(i.Unverified, match="did not answer"):
        check(reader.token(SERVICE, METHOD, NOW + 60), accounts.directory())
