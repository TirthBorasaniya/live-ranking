"""The ranker and the feed function in processes of their own, with made-up readers."""

import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast

import httpx
import numpy as np
import pyarrow as pa
import pytest

from live_ranking.events import Event
from live_ranking.learning import trees
from live_ranking.live import copies, end_to_end, running, teaching
from live_ranking.ranking import cli
from live_ranking.ranking.chosen import RANKER_SETTINGS
from live_ranking.serving.web import Handler
from live_ranking.storage.store import Store
from tests.made_up_days import HOUR_US, made_up_days
from tests.memory import MemoryStore
from tests.test_cases import CASE_DAY
from tests.test_ranking_service import Moderation

ROOT = Path(__file__).resolve().parents[1]


class Ticking:
    """A live stream in which nothing happens but that time goes by."""

    name, host = "test", "test"

    def events(self, start_us: int, end_us: int) -> Iterator[Event]:
        for seq in range(1, 10**9):
            yield Event(seq, time.time_ns() // 1000, "did:tick", "account", active=True)
            time.sleep(0.02)


def ranker(home: str) -> Handler:
    service, *_ = running.start(Path(home), Ticking(), Moderation().check(), look_back_us=HOUR_US)
    return service.handle


def with_real_names(events: list[Event]) -> list[Event]:
    """Give the made-up people names like those of real accounts."""

    def named(text: str) -> str:
        return re.sub(
            r"did:p(\d)(\d)", lambda m: f"did:plc:{'abcdefghij'[int(m[1])]}{m[2]}".ljust(32, "z"), text
        )

    def plain(text: str) -> str:
        return named(text).translate(str.maketrans("0189", "wxyv")) if text.startswith("did:p") else text

    found = []
    for event in events:
        record = json.dumps(event.record)
        for name in set(re.findall(r"did:p\d\d", record)):
            record = record.replace(name, plain(name))
        found.append(replace(event, did=plain(event.did), record=json.loads(record)))
    return found


def with_a_small_model(tmp_path: Path) -> Path:
    """Return a private folder with a model that has learned nothing."""
    random = np.random.default_rng(1)
    known = {name: random.random(500).astype(np.float32) for name in RANKER_SETTINGS.numbers}
    settings = trees.Settings((), RANKER_SETTINGS.numbers, leaves=4, rounds=5)
    model = trees.fit(pa.table(known), (random.random(500) < 0.5).astype(float), np.ones(500), settings)
    made = tmp_path / "data" / cli.FOLDER
    made.mkdir(parents=True)
    (made / teaching.FILE).write_text(json.dumps({"model": model.to_json()}))
    return made


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return with_a_small_model(tmp_path)


def test_readers_get_a_list_until_the_ranker_stops_and_when_it_is_back(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "SETTINGS_DAY": CASE_DAY, "READERS": 4, "OTHERS": 2, "PER_SECOND": 20.0, "_LATE_S": math.inf,
    }.items():  # fmt: skip
        monkeypatch.setattr(end_to_end, name, value)
    store = cast(Store, MemoryStore(with_real_names(made_up_days(2, events=3000))))
    found = end_to_end.measure(store, folder, ranker)
    runs, stopped, again = (
        found[when] for when in ("while_it_runs", "while_it_is_stopped", "after_a_restart")
    )
    assert (runs["visits"], runs["with_a_list_of_their_own"], runs["with_popular_posts"]) == (4, 4, {})
    assert (stopped["with_a_list_of_their_own"], stopped["with_popular_posts"]) == (0, {"no answer": 2})
    assert (again["with_a_list_of_their_own"], again["with_popular_posts"]) == (2, {})
    assert 0 < runs["answer"]["median_ms"] <= runs["answer"]["longest_ms"] < 5000
    assert 0 <= runs["data_behind"]["median_ms"] < 5000
    assert found["ranker"]["in_memory"]["hours"] > 20
    assert found["ranker"]["largest_memory_bytes"] > 1e7


SERVE = """
import sys
from pathlib import Path
from live_ranking import logs
from live_ranking.live import running
from tests.test_end_to_end import Moderation, Ticking
logs.set_up()
running.LiveSource = lambda host: Ticking()
running.post_check = lambda: Moderation().check()
running.serve(Path(sys.argv[1]), 0, 1.0)
"""


@contextmanager
def running_command(*command: str, **environment: str) -> Iterator[str]:
    """Run Python until the end of the block, and return the address at which it answers."""
    with subprocess.Popen(
        [sys.executable, *command], cwd=ROOT, stderr=subprocess.PIPE, text=True, env=os.environ | environment
    ) as process:
        assert process.stderr
        listening = next(line for line in process.stderr if '"event": "listening"' in line)
        yield f"http://127.0.0.1:{json.loads(listening)['port']}"
        process.send_signal(signal.SIGTERM)
        assert process.wait(30) == 0


def test_the_feeds_are_served_on_this_computer(tmp_path: Path) -> None:
    command = ["-m", "live_ranking.cli", "--data-dir", str(tmp_path), "serve", "--port", "0"]
    who = ["--publisher", "did:plc:owner", "--contact", "x.test", "--ranker", "http://127.0.0.1:9"]
    with running_command(*command, *who, LIVE_RANKING_READER_KEY="k" * 32) as address:
        about = httpx.get(f"{address}/xrpc/app.bsky.feed.describeFeedGenerator").json()
    names = [feed["uri"].rpartition("/")[2] for feed in about["feeds"]]
    assert (about["did"], names) == ("did:web:localhost", ["popular-now", "personal-now"])


def test_the_ranker_leaves_a_copy_when_it_is_asked_to_stop(folder: Path) -> None:
    with running_command("-c", SERVE, str(folder)) as address:
        assert httpx.get(f"{address}/status").json()["seconds_behind"] < 3600
    assert copies.load(folder / running.COPY).known_us >= time.time_ns() // 1000 - HOUR_US


def test_without_a_model_the_ranker_does_not_start(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--data-dir", str(tmp_path), "serve"]) == 1
    assert "no model has learned" in capfd.readouterr().err


def test_the_readme_says_what_was_measured() -> None:
    feed, stream, model = (
        json.loads((ROOT / f"results/ranker-live-{name}.json").read_text())["result"]
        for name in ("feed", "stream", "model")
    )
    readme = " ".join((ROOT / "README.md").read_text().split())
    assert feed["while_it_runs"]["within_a_second"] >= 0.95
    for when in ("while_it_runs", "while_it_is_stopped", "after_a_restart"):
        visits, own, popular, answer = (
            feed[when][each]
            for each in ("visits", "with_a_list_of_their_own", "with_popular_posts", "answer")
        )
        times = " | ".join(f"{answer[each] / 1000:.2f} s" for each in ("median_ms", "p95_ms", "longest_ms"))
        assert f" | {visits} | {own} | {sum(popular.values())} | {times} |" in readme
    assert [stream[name]["different"] for name in ("likes", "reposts", "posts")] == [0, 0, 0]
    assert f"with {stream['events']:,} events" in readme
    assert f"{stream['likes']['undone_or_deleted']:,} undone likes" in readme
    assert f"[{100 * model['more_ndcg']['value']:.0f}% (" in readme
