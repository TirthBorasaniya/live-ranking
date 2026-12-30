"""Keeps the live state up to date from the live stream.

The events go through the rules of the collector and the SQL of ``ranking``, a second at a time. So the state
holds what the stored hours will have.
"""

import logging
import time
from collections.abc import Callable
from pathlib import Path
from threading import Event as Flag
from typing import Final

import duckdb

from live_ranking.events import HourUnavailable, Source, SourceError, from_us
from live_ranking.live import copies
from live_ranking.live.news import read
from live_ranking.live.state import HOURS, State
from live_ranking.ranking.protocol import HOUR_US
from live_ranking.rows import HourRows
from live_ranking.storage.store import floor_hour

log = logging.getLogger(__name__)

SECOND_US: Final = 1_000_000
# A state that is further behind is not asked. The ranker was tested with hourly data, which are up to 70
# minutes old, and was still far better than the popular posts.
OLDEST_US: Final = HOUR_US
# The stream is taken in piece by piece. Many small pieces cost more, so they are longer while it catches up.
SHORTEST_US: Final = SECOND_US
LONGEST_US: Final = 300 * SECOND_US
COPY_EVERY_S: Final = 600.0
# How long to wait after the stream has failed several times in a row.
BREAK_S: Final = 30.0
_FOREVER_US: Final = 2**62


def begin(copy: Path, now_us: int, look_back_us: int) -> State:
    """Return the state of the last copy. Without a usable one, return an empty state of some time ago."""
    try:
        state = copies.load(copy)
    except FileNotFoundError:
        log.info("there is no copy yet")
    except Exception as error:  # whatever is wrong with it
        log.warning("the copy cannot be read", extra={"kind": type(error).__name__})
    else:
        if state.known_us > now_us - HOURS * HOUR_US:
            return state
        log.info("everything in the copy is too old")
    return State(known_us=now_us - look_back_us)


class Follower:
    """Reads the stream in a thread of its own, the only one that changes the state.

    It never gives up. While the stream is down, the state gets old, and whoever asks it can see that.
    ``ready`` is set as soon as the state is recent enough to be asked. Without a folder for the ``copy``,
    nothing is written.
    """

    def __init__(
        self,
        state: State,
        source: Source,
        copy: Path | None,
        *,
        now: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.state = state
        self.ready = Flag()
        self._source, self._copy, self._now, self._clock = source, copy, now, clock
        self._copied_at = clock()
        self._stopped = Flag()

    def stop(self) -> None:
        self._stopped.set()

    def run(self) -> None:
        """Follow the stream until ``stop``, and leave a copy behind."""
        with duckdb.connect(config={"threads": 1}) as con:
            while not self._stopped.is_set():
                try:
                    self._follow(con)
                except (SourceError, HourUnavailable) as error:
                    log.error("the stream failed", extra={"kind": type(error).__name__, "reason": str(error)})
                    self._stopped.wait(BREAK_S)
                except Exception:
                    log.exception("the stream could not be taken in")
                    self._stopped.wait(BREAK_S)
        self._save()

    def behind_us(self) -> int:
        """Return how old the state is."""
        return self._now_us() - self.state.known_us

    def _now_us(self) -> int:
        return round(self._now() * SECOND_US)

    def _follow(self, con: duckdb.DuckDBPyConnection) -> None:
        """Read the stream from where the state ends. A piece that is not complete is read again next time."""
        piece = self._piece()
        for event in self._source.events(piece.begin_us, _FOREVER_US):
            while event.seen_us >= piece.before_us:
                self._take(con, piece)
                if self._stopped.is_set():
                    return
                piece = self._piece()
            piece.rows.add(event)

    def _piece(self) -> "_Piece":
        # After a very long break, the time that the state would forget at once is passed over.
        begin_us = max(self.state.known_us, self._now_us() - HOURS * HOUR_US)
        return _Piece(begin_us, min(max(self.behind_us() // 10, SHORTEST_US), LONGEST_US))

    def _take(self, con: duckdb.DuckDBPyConnection, piece: "_Piece") -> None:
        self.state.take(read(con, piece.rows.finish(), piece.begin_us, piece.before_us))
        if self.behind_us() <= OLDEST_US:
            self.state.prepare()
            if not self.ready.is_set():
                log.info("ready", extra={"seconds_behind": round(self.behind_us() / SECOND_US, 1)})
                self.ready.set()
        if self._clock() - self._copied_at >= COPY_EVERY_S:
            self._save()

    def _save(self) -> None:
        """Bring the copy up to date. The one before stays if this fails."""
        try:
            if self._copy:
                copies.save(self.state, self._copy)
        except OSError as error:
            log.error("the copy failed", extra={"kind": type(error).__name__})
        self._copied_at = self._clock()


class _Piece:
    """The events of a short time within one hour."""

    def __init__(self, begin_us: int, length_us: int) -> None:
        self.begin_us, self.rows = begin_us, HourRows(floor_hour(from_us(begin_us)))
        self.before_us = min(begin_us + length_us, self.rows.end_us)
