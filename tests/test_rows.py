from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from live_ranking.events import HOUR_US, LIKE, POST, REPOST, Event, from_us, parse_time_us, tid_time_us, to_us
from live_ranking.rows import MAX_TEXT, HourRows, TooManyRejects, split_uri
from tests.helpers import START, account, delete, iso, post, reaction, tid

T = to_us(START)


def rows_of(*events: Event) -> dict[str, list[dict[str, Any]]]:
    rows = HourRows(START)
    for event in events:
        rows.add(event)
    return {name: table.to_pylist() for name, table in rows.finish().items()}


@given(st.integers(0, 2**53 - 1))
def test_record_key_holds_its_creation_time(time_us: int) -> None:
    assert tid_time_us(tid(time_us)) == time_us


@pytest.mark.parametrize("key", ["", "self", "3l3qo2vuowo2", "3l3qo2vuowo20", "3L3QO2VUOWO2B"])
def test_other_keys_have_no_time(key: str) -> None:
    assert tid_time_us(key) is None


@given(st.integers(0, 4 * 10**15))
def test_time_conversion_is_exact(time_us: int) -> None:
    assert to_us(from_us(time_us)) == time_us
    assert parse_time_us(iso(time_us)) == time_us


@pytest.mark.parametrize("text", [None, 5, "", "yesterday", "2026-13-01T00:00:00Z", "9" * 100])
def test_bad_times_are_none(text: object) -> None:
    assert parse_time_us(text) is None


def test_event_time_is_kept_apart_from_the_clients_clock() -> None:
    event = post(1, T + 7, "did:a", tid(T), "hello")
    assert event.record is not None
    row = rows_of(
        Event(
            1, T + 7, "did:a", "create", POST, tid(T), {**event.record, "createdAt": "2099-01-01T00:00:00Z"}
        )
    )["posts"][0]
    assert row["seen_at"] == from_us(T + 7)
    assert row["seen_hour"] == START
    assert row["created_at"] == datetime(2099, 1, 1, tzinfo=UTC)


def test_post_content() -> None:
    record: dict[str, Any] = {
        "langs": ["en", 7],
        "reply": {
            "root": {"uri": "at://did:r/app.bsky.feed.post/1"},
            "parent": {"uri": "at://did:p/app.bsky.feed.post/2"},
        },
        "embed": {
            "$type": "app.bsky.embed.recordWithMedia",
            "record": {"record": {"uri": "at://did:q/app.bsky.feed.post/3"}},
            "media": {"$type": "app.bsky.embed.images", "images": [{"alt": "a cat"}, {"alt": ""}, "broken"]},
        },
        "facets": [{"features": [{"tag": "cats"}, {"uri": "https://example.com"}]}],
        "tags": ["pets"],
        "labels": {"values": [{"val": "nudity"}]},
    }
    row = rows_of(post(1, T, "did:a", tid(T), "text", **record))["posts"][0]
    assert (row["langs"], row["tags"], row["labels"], row["alts"]) == (
        ["en"],
        ["cats", "pets"],
        ["nudity"],
        ["a cat"],
    )
    assert (row["embed"], row["quote"]) == ("recordWithMedia", "at://did:q/app.bsky.feed.post/3")
    assert (row["reply_root"], row["reply_parent"]) == (
        "at://did:r/app.bsky.feed.post/1",
        "at://did:p/app.bsky.feed.post/2",
    )


@pytest.mark.parametrize(
    ("embed", "expected"),
    [
        (
            {"$type": "app.bsky.embed.external", "external": {"uri": "u", "title": "t", "description": "d"}},
            ("external", None, "u", "t", "d", []),
        ),
        (
            {"$type": "app.bsky.embed.record", "record": {"uri": "at://q/c/r"}},
            ("record", "at://q/c/r", None, None, None, []),
        ),
        ({"$type": "app.bsky.embed.video", "alt": "a clip"}, ("video", None, None, None, None, ["a clip"])),
        (
            {"$type": "app.bsky.embed.gallery", "items": [{"alt": "one"}, {"alt": "two"}]},
            ("gallery", None, None, None, None, ["one", "two"]),
        ),
        ({"$type": "app.bsky.embed.new"}, ("new", None, None, None, None, [])),
        ("nonsense", (None, None, None, None, None, [])),
    ],
)
def test_embeds(embed: object, expected: tuple[object, ...]) -> None:
    row = rows_of(post(1, T, "did:a", tid(T), "x", embed=embed))["posts"][0]
    assert (
        tuple(row[c] for c in ("embed", "quote", "link_uri", "link_title", "link_description", "alts"))
        == expected
    )


def test_text_from_the_network_is_bounded() -> None:
    row = rows_of(post(1, T, "did:a", tid(T), "x" * 10**6, langs=["y" * 10**5] * 10**4))["posts"][0]
    assert len(row["text"]) == MAX_TEXT
    assert len(row["langs"]) == 50
    assert max(map(len, row["langs"])) == 200


def test_reactions() -> None:
    like = reaction(1, T, "did:b", tid(T), ("did:a", "k"))
    assert like.record is not None
    through = {**like.record, "via": {"uri": "at://did:c/app.bsky.feed.repost/r"}}
    out = rows_of(
        like,
        Event(2, T, "did:d", "create", LIKE, tid(T), through),
        reaction(3, T, "did:b", tid(T), ("did:a", "k"), kind=REPOST),
    )
    assert [(r["did"], r["subject_did"], r["subject_rkey"], r["via_did"]) for r in out["likes"]] == [
        ("did:b", "did:a", "k", None),
        ("did:d", "did:a", "k", "did:c"),
    ]
    assert len(out["reposts"]) == 1


def test_likes_of_feeds_and_edited_likes_are_skipped() -> None:
    rows = HourRows(START)
    rows.add(
        Event(
            1,
            T,
            "did:b",
            "create",
            LIKE,
            tid(T),
            {"subject": {"uri": "at://did:a/app.bsky.feed.generator/f"}},
        )
    )
    rows.add(Event(2, T, "did:b", "update", LIKE, tid(T), {"subject": {"uri": f"at://did:a/{POST}/f"}}))
    rows.add(Event(3, T, "did:b", "create", "app.bsky.graph.follow", tid(T), {}))
    assert sum(table.num_rows for table in rows.finish().values()) == 0
    assert rows.counts["skipped"] == 3


def test_old_records_sent_again_are_not_new() -> None:
    day = 24 * HOUR_US
    by_key = post(1, T, "did:a", tid(T - day - 1), "old")
    by_time = Event(2, T, "did:a", "create", POST, "custom", {"text": "old", "createdAt": iso(T - day - 1)})
    fresh = post(3, T, "did:a", tid(T - day + 1), "late but new")
    out = rows_of(by_key, by_time, Event(3, T, "did:a", "create", POST, fresh.rkey, {"text": "late but new"}))
    assert [r["rkey"] for r in out["resent"]] == [by_key.rkey, "custom"]
    assert [r["text"] for r in out["posts"]] == ["late but new"]


def test_deletes_edits_and_account_events() -> None:
    out = rows_of(
        delete(1, T, "did:a", "k"),
        delete(2, T, "did:a", "k", LIKE),
        post(3, T, "did:a", tid(T), "new version", kind="update"),
        account(4, T, "did:a", "deleted"),
        Event(5, T, "did:b", "sync"),
    )
    assert [(r["collection"], r["rkey"]) for r in out["deletes"]] == [("post", "k"), ("like", "k")]
    assert [r["text"] for r in out["post_edits"]] == ["new version"]
    assert [(r["event"], r["active"], r["status"]) for r in out["account_events"]] == [
        ("status", False, "deleted"),
        ("sync", True, None),
    ]


def test_an_edit_long_after_posting_removes_the_stored_version() -> None:
    old = tid(T - 25 * HOUR_US)
    out = rows_of(
        post(1, T, "did:a", old, "rewritten", kind="update"),
        post(2, T, "did:a", tid(T), "typo", kind="update"),
    )
    assert [(r["collection"], r["rkey"]) for r in out["deletes"]] == [("post", old)]
    assert [r["text"] for r in out["post_edits"]] == ["typo"]


def test_unreadable_records_are_counted_without_their_content() -> None:
    out = rows_of(
        Event(1, T, "did:a", "create", POST, tid(T), {"text": 5}),
        Event(2, T, "did:a", "create", LIKE, tid(T), {"subject": "secret"}),
        Event(3, T, "did:a", "create", POST, tid(T), None),
    )
    assert [(r["collection"], r["reason"]) for r in out["rejects"]] == [
        ("post", "no text"),
        ("like", "no subject"),
        ("post", "no record"),
    ]
    assert "did" not in out["rejects"][0]


def test_a_changed_format_fails_the_hour() -> None:
    rows = HourRows(START)
    for seq in range(1, 102):
        rows.add(Event(seq, T, "did:a", "create", LIKE, tid(T), {}))
    with pytest.raises(TooManyRejects):
        rows.finish()


def test_events_must_belong_to_the_hour_and_be_in_order() -> None:
    rows = HourRows(START)
    rows.add(delete(5, T, "did:a", "k"))
    for bad in (
        delete(5, T, "did:a", "k"),
        delete(4, T, "did:a", "k"),
        delete(6, T - 1, "did:a", "k"),
        delete(6, T + HOUR_US, "did:a", "k"),
    ):
        with pytest.raises(ValueError, match=r"outside|order"):
            rows.add(bad)
    with pytest.raises(ValueError, match="whole hour"):
        HourRows(START.replace(minute=5))


@pytest.mark.parametrize("uri", ["", "at://", "at://a/b", "http://a/b/c", "at://a/b/c/d", "at://a//c"])
def test_malformed_uris(uri: str) -> None:
    assert split_uri(uri) is None


JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=5),
    lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=5), c, max_size=3),
    max_leaves=8,
)
FIELDS = st.sampled_from(
    ["text", "langs", "reply", "embed", "facets", "tags", "labels", "subject", "via", "createdAt"]
)


@given(
    st.sampled_from([POST, LIKE, REPOST]),
    st.sampled_from(["create", "update"]),
    st.dictionaries(FIELDS, JSON, max_size=6),
)
def test_no_record_can_break_an_hour(collection: str, kind: str, record: dict[str, Any]) -> None:
    rows = HourRows(START)
    rows.add(Event(1, T, "did:a", kind, collection, "k", record))
    assert sum(table.num_rows for table in rows.finish().values()) + rows.counts["skipped"] == 1
