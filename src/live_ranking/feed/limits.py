"""Limits the time for work that cannot be interrupted, such as a question to another server."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Final

_THREADS: Final = ThreadPoolExecutor(32, "limited")


def within[T](seconds: float, do: Callable[[], T]) -> T:
    """Return what a function returns. If it takes longer, raise TimeoutError and let it end by itself."""
    return _THREADS.submit(do).result(seconds)
