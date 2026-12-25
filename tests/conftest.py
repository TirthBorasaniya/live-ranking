from collections.abc import Iterator
from pathlib import Path

import pytest

from live_ranking.storage.current import DUCKDB
from live_ranking.storage.store import Store

# Starting a thread pool for a handful of rows costs more than the query.
DUCKDB["threads"] = 1


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.local(tmp_path / "data") as opened:
        yield opened
