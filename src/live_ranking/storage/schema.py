"""Table schemas. Every table is partitioned by the hour in which its rows were first seen."""

from typing import Final

from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import IdentityTransform
from pyiceberg.types import (
    BooleanType,
    IcebergType,
    ListType,
    LongType,
    NestedField,
    StringType,
    TimestamptzType,
)

STRING, LONG, TIME, BOOL = StringType(), LongType(), TimestamptzType(), BooleanType()
LIST: Final = "list"


def _schema(*columns: tuple[str, IcebergType | str, bool]) -> Schema:
    """Build a schema from (name, type, required) with field ids in order; lists hold strings."""
    fields, element = [], 100
    for number, (name, kind, required) in enumerate(columns, start=1):
        if kind == LIST:
            element += 1
            field_type: IcebergType = ListType(element_id=element, element=STRING, element_required=True)
        else:
            assert isinstance(kind, IcebergType)
            field_type = kind
        fields.append(NestedField(number, name, field_type, required=required))
    return Schema(*fields)


_SEEN: Final = (("seen_hour", TIME, True), ("seen_at", TIME, True), ("seq", LONG, True))
_KEY: Final = (("did", STRING, True), ("rkey", STRING, True))
_CONTENT: Final = (
    ("created_at", TIME, False),
    ("text", STRING, True),
    ("langs", LIST, True),
    ("reply_parent", STRING, False),
    ("reply_root", STRING, False),
    ("embed", STRING, False),
    ("quote", STRING, False),
    ("link_uri", STRING, False),
    ("link_title", STRING, False),
    ("link_description", STRING, False),
    ("alts", LIST, True),
    ("tags", LIST, True),
    ("labels", LIST, True),
)
_REACTION: Final = (
    *_KEY,
    ("subject_did", STRING, True),
    ("subject_rkey", STRING, True),
    ("via_did", STRING, False),
)

# When a repo resync last sent the record again. It proves that the record still existed then.
_AGAIN: Final = (("sent_again_at", TIME, False),)

CONTENT_COLUMNS: Final = tuple(name for name, _, _ in _CONTENT)

SCHEMAS: Final[dict[str, Schema]] = {
    "posts": _schema(*_SEEN, *_KEY, *_CONTENT, ("edited_at", TIME, False), *_AGAIN),
    # New versions of posts. The purge merges the newest version into the post it belongs to.
    "post_edits": _schema(*_SEEN, *_KEY, *_CONTENT, *_AGAIN),
    "likes": _schema(*_SEEN, *_REACTION, *_AGAIN),
    "reposts": _schema(*_SEEN, *_REACTION, *_AGAIN),
    "deletes": _schema(*_SEEN, *_KEY, ("collection", STRING, True)),
    "account_events": _schema(
        *_SEEN,
        ("did", STRING, True),
        ("event", STRING, True),
        ("active", BOOL, True),
        ("status", STRING, False),
    ),
    # Keys of old records that a repo resync or an import sent again. They are not new activity.
    "resent": _schema(*_SEEN, *_KEY, ("collection", STRING, True)),
    # Events that could not be read. Holds no account id and no content.
    "rejects": _schema(*_SEEN, ("collection", STRING, True), ("reason", STRING, True)),
}

# Tables of records that a user can delete, with the short collection name used in deletes and resent.
RECORDS: Final = {"posts": "post", "post_edits": "post", "likes": "like", "reposts": "repost"}

LEDGER: Final = _schema(
    ("hour", TIME, True),
    ("source", STRING, True),
    ("host", STRING, True),
    ("first_seq", LONG, True),
    ("last_seq", LONG, True),
    ("events", LONG, True),
    *((name, LONG, True) for name in SCHEMAS),
    ("skipped", LONG, True),
    ("collected_at", TIME, True),
    ("purged_at", TIME, False),
    ("purged_through", TIME, False),
)

BY_HOUR: Final = PartitionSpec(
    PartitionField(source_id=1, field_id=1000, transform=IdentityTransform(), name="seen_hour")
)

PROPERTIES: Final = {
    "write.parquet.compression-codec": "zstd",
    # Readers decode whole row groups. The default of a million rows would be an hour of likes in one piece.
    "write.parquet.row-group-limit": "100000",
    # Column bounds would copy the start of each text and account id into metadata files.
    "write.metadata.metrics.default": "counts",
    "write.metadata.metrics.column.seen_at": "full",
    # Commits are checked for conflicts with these bounds. Without them, storing one hour would clash with
    # rewriting any other.
    "write.metadata.metrics.column.seen_hour": "full",
    "write.metadata.delete-after-commit.enabled": "true",
    "write.metadata.previous-versions-max": "5",
    "commit.manifest-merge.enabled": "true",
}
