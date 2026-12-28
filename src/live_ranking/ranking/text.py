"""Turns the text of posts into vectors.

The model has a vector for each of half a million tokens from 101 languages. The vector of a text is the
average over its tokens, so no neural network has to run: https://huggingface.co/minishlab/potion-multilingual-128M
(MIT license).
"""

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

import httpx
import numpy as np
from numpy.typing import NDArray
from scipy import sparse
from tokenizers import Tokenizer, Truncation, set_max_threads

# A fixed version of the model, so that everyone gets the same vectors.
_ADDRESS: Final = "https://huggingface.co/minishlab/potion-multilingual-128M/resolve/73908c3438cf03b6a01bcb9611d62b23d0726f08"
_VECTORS: Final = "model.safetensors"
_TOKENS: Final = "tokenizer.json"
# The SHA-256 sum of each file.
FILES: Final = {
    name: checksum
    for checksum, name in map(
        str.split, Path(__file__).with_name("text-model.sha256").read_text().splitlines()
    )
}
# A post has at most 300 characters. Descriptions of its pictures can be longer, and say less at the end.
_SHORT: Final = Truncation(max_length=256)
_THREADS: Final = 4


class ModelProblem(Exception):
    """The files of the model are missing or are not the ones that were asked for."""


def fetch(folder: Path) -> int:
    """Download the files of the model that are not in ``folder`` yet. Returns the size of all of them."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, checksum in FILES.items():
        if _is_right(folder / name, checksum):
            continue
        partly = folder / f"{name}.part"
        with (
            httpx.stream("GET", f"{_ADDRESS}/{name}", follow_redirects=True, timeout=60) as answer,
            partly.open("wb") as file,
        ):
            answer.raise_for_status()
            for part in answer.iter_bytes():
                file.write(part)
        if not _is_right(partly, checksum):
            raise ModelProblem(f"{name} differs from the published file")
        partly.replace(folder / name)
    return sum((folder / name).stat().st_size for name in FILES)


def _is_right(path: Path, checksum: str) -> bool:
    if not path.exists():
        return False
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == checksum


class TextModel:
    def __init__(self, folder: Path) -> None:
        if not all((folder / name).exists() for name in FILES):
            raise ModelProblem('the text model is missing. Run "bluesky-ranker describe"')
        set_max_threads(_THREADS)
        self._tokens = Tokenizer.from_file(str(folder / _TOKENS)).compile()
        self._vectors = _read(folder / _VECTORS)["embeddings"]
        self._unknown = self._tokens.token_to_id("[UNK]")

    @property
    def width(self) -> int:
        return int(self._vectors.shape[1])

    def vectors(self, texts: Sequence[str]) -> NDArray[np.float32]:
        """Return one row of length 1 per text. A text without a known token has a row of zeros."""
        found = self._tokens.encode_batch(texts, add_special_tokens=False, padding=None, truncation=_SHORT)
        lengths = np.fromiter(map(len, found), np.int64, len(found))
        tokens = np.concatenate([np.empty(0, np.int64), *(np.from_dlpack(each.ids_dlpack) for each in found)])
        ends = np.concatenate([[0], np.cumsum(lengths)])
        known = (tokens != self._unknown).astype(np.float32)
        counted = sparse.csr_matrix((known, tokens, ends), shape=(len(found), len(self._vectors)))
        total = np.asarray(counted @ self._vectors, np.float32)
        length = np.linalg.norm(total, axis=1, keepdims=True)
        return np.asarray(total / np.where(length > 0, length, 1), np.float32)


def _read(path: Path) -> dict[str, NDArray[Any]]:
    """Open the arrays of a safetensors file: the length of a header, the header, and the numbers."""
    with path.open("rb") as file:
        length = int.from_bytes(file.read(8), "little")
        header = json.loads(file.read(length))
    kinds = {"F32": np.float32, "F16": np.float16, "I64": np.int64, "I32": np.int32}
    return {
        name: np.memmap(
            path, kinds[each["dtype"]], "r", 8 + length + each["data_offsets"][0], tuple(each["shape"])
        )
        for name, each in header.items()
        if name != "__metadata__"
    }
