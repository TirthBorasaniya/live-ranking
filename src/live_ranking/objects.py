"""Files by key, in a local folder or in an S3 bucket. Keys use forward slashes on both."""

import os
import secrets
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

# The most keys that S3 deletes in one request.
DELETE_BATCH: Final = 1000


@dataclass(frozen=True, slots=True)
class Item:
    key: str
    size: int
    changed_at: datetime


class Objects(Protocol):
    """``prefix`` always ends with a slash, so that it means the same in a folder and in a bucket."""

    def read(self, key: str) -> bytes | None:
        """Return the content, or None if there is no such key."""
        ...

    def write(self, key: str, data: bytes) -> None:
        """Store the content under the key. Readers see the old or the new content, never a part."""
        ...

    def items(self, prefix: str) -> Iterator[Item]:
        """List everything under ``prefix``."""
        ...

    def folders(self, prefix: str) -> list[str]:
        """Return the names directly under ``prefix`` that have something below them."""
        ...

    def remove(self, keys: Iterable[str]) -> None:
        """Remove keys. One that is already gone is not an error."""
        ...


class Folder:
    """A private local folder."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def read(self, key: str) -> bytes | None:
        try:
            return (self.root / key).read_bytes()
        except FileNotFoundError:
            return None

    def write(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        part = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
        part.write_bytes(data)
        part.replace(path)

    def items(self, prefix: str) -> Iterator[Item]:
        for folder, _, names in os.walk(self.root / prefix):
            for name in names:
                path = Path(folder) / name
                info = path.stat()
                changed_at = datetime.fromtimestamp(info.st_mtime, UTC)
                yield Item(path.relative_to(self.root).as_posix(), info.st_size, changed_at)

    def folders(self, prefix: str) -> list[str]:
        root = self.root / prefix
        found = sorted(path for path in root.iterdir() if path.is_dir()) if root.is_dir() else []
        # Empty folders stay behind when files are removed. A bucket has no such thing.
        return [path.name for path in found if any(names for _, _, names in os.walk(path))]

    def remove(self, keys: Iterable[str]) -> None:
        for key in keys:
            (self.root / key).unlink(missing_ok=True)


class Bucket:
    """An S3 bucket. The client decides about time limits and retries."""

    def __init__(self, name: str, client: "S3Client") -> None:
        self.name = name
        self._client = client

    def read(self, key: str) -> bytes | None:
        try:
            return self._client.get_object(Bucket=self.name, Key=key)["Body"].read()
        except self._client.exceptions.NoSuchKey:
            return None

    def write(self, key: str, data: bytes) -> None:
        self._client.put_object(Bucket=self.name, Key=key, Body=data)

    def items(self, prefix: str) -> Iterator[Item]:
        for page in self._client.get_paginator("list_objects_v2").paginate(Bucket=self.name, Prefix=prefix):
            for found in page.get("Contents", []):
                yield Item(found["Key"], found["Size"], found["LastModified"])

    def folders(self, prefix: str) -> list[str]:
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self.name, Prefix=prefix, Delimiter="/"
        )
        return [
            found["Prefix"].removeprefix(prefix).rstrip("/")
            for page in pages
            for found in page.get("CommonPrefixes", [])
        ]

    def remove(self, keys: Iterable[str]) -> None:
        for batch in batched(keys, DELETE_BATCH, strict=False):
            answer = self._client.delete_objects(
                Bucket=self.name, Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True}
            )
            if errors := answer.get("Errors"):
                raise OSError(f"S3 refused to remove {len(errors)} files: {errors[0].get('Code')}")
