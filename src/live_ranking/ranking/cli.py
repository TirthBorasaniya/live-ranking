"""Command line of the ranker for Bluesky. Prints counts and measures only, never accounts or posts."""

import argparse
import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final

from live_ranking import logs, results
from live_ranking.events import HourUnavailable
from live_ranking.features import parity, stream
from live_ranking.live import check, end_to_end, running, second_reading, showing, teaching
from live_ranking.live.state import HOURS
from live_ranking.live.teaching import NoModel
from live_ranking.ranking import choose, final, text
from live_ranking.ranking.descriptions import describe
from live_ranking.ranking.protocol import HISTORY_DAY, LEARNING_DAYS, SETTINGS_DAY, Sealed
from live_ranking.storage.store import Store

type Command = Callable[[Store, argparse.Namespace], dict[str, Any]]

DATA_VARIABLE: Final = "LIVE_RANKING_DATA_DIR"
# Descriptions and models lie next to the collected data. They come from it and are as private.
FOLDER: Final = "ranker"


class Usage(Exception):
    """The command lacks something that it needs."""


EXPECTED: Final = (
    Usage,
    Sealed,
    final.Refused,
    HourUnavailable,
    results.NotReproducible,
    text.ModelProblem,
    stream.JobFailed,
    parity.Unproven,
    NoModel,
    showing.NotShown,
    FileNotFoundError,
)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command. Returns 0 on success and 1 if it could not do its work."""
    options = _parser().parse_args(argv)
    log = logs.set_up()
    try:
        if options.data_dir is None:
            raise Usage(f"give --data-dir or set {DATA_VARIABLE}")
        origin = results.origin(options.write) if options.write else None
        with Store.local(options.data_dir) as store:
            result = options.run(store, options)
        if origin:
            results.write(options.write, origin, result)
    except EXPECTED as error:
        log.error(
            "command failed",
            extra={"command": options.command, "kind": type(error).__name__, "reason": str(error)},
        )
        return 1
    print(json.dumps(result, indent=2))
    return 0


def _describe(store: Store, options: argparse.Namespace) -> dict[str, Any]:
    folder = options.data_dir / FOLDER
    size = text.fetch(folder / "text-model")
    model = text.TextModel(folder / "text-model")
    days = (HISTORY_DAY, *LEARNING_DAYS, SETTINGS_DAY)
    described = {f"{day:%Y-%m-%d}": describe(store, folder / choose.DESCRIBED, model, day) for day in days}
    return {"bytes_of_the_text_model": size, "described_posts": described}


def _test(store: Store, options: argparse.Namespace) -> dict[str, Any]:
    return final.run(store, options.write)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bluesky-ranker", description=__doc__)
    data = os.environ.get(DATA_VARIABLE)
    parser.add_argument(
        "--data-dir", type=Path, default=Path(data) if data else None, help=f"default: {DATA_VARIABLE}"
    )
    parser.add_argument("--write", type=Path, metavar="FILE", help="also write the result to this file")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run, about in (
        ("describe", _describe, "download the text model (531 MB) and describe the posts of the open days"),
        ("shared-likes", _of_store(choose.shared_likes), "choose how to follow people with the same likes"),
        ("known-authors", _of_store(choose.known_authors), "choose how to show posts of known authors"),
        ("towers", _of_folder(choose.two_towers), "teach the two towers and choose their settings"),
        ("ranker", _of_folder(choose.second_step), "choose the model of the ranker and compare all methods"),
        ("without-towers", _of_folder(choose.without_towers), "test whether the ranker needs the towers"),
        ("freshness", _of_store(choose.freshness), "compare fresh with hourly counters (needs Java)"),
        ("rehearse", _of_store(final.rehearse), "do the final test on the settings day (needs Java)"),
        ("test", _test, "open the test day, once (needs Java and --write)"),
        ("live", _of_store(check.compare), "compare the live ranking with the SQL, on the settings day"),
        ("live-stream", _of_nothing(second_reading.compare), "compare the live state with a second reading"),
        ("live-speed", _of_store(check.measure), "measure memory, speed and restart of the live ranking"),
        ("teach", _of_folder(teaching.teach), "let a model learn for the live ranking, and compare it"),
        ("live-feed", _of_folder(end_to_end.measure), "measure the personal feed, from request to answer"),
    ):
        commands.add_parser(name, help=about, description=about).set_defaults(run=run)
    about = "follow Bluesky's live stream, and rank for the feed function on this computer"
    command = commands.add_parser("serve", help=about, description=about)
    command.add_argument("--port", type=int, default=8001)
    command.add_argument(
        "--look-back", type=float, default=HOURS, metavar="HOURS",
        help="where to begin without a copy of the state (a day of the stream is a download of about 10 GB)",
    )  # fmt: skip
    command.set_defaults(run=_serve)
    about = "show the list for one account on a page of this computer, next to the popular posts"
    command = commands.add_parser("show", help=about, description=showing.__doc__)
    command.add_argument("handle", help="Bluesky handle, such as name.bsky.social")
    command.add_argument("--languages", default="en", help="for the popular posts, such as en,pt")
    command.add_argument("--port", type=int, default=8002)
    command.add_argument(
        "--open-hours", type=float, default=2, help="end after this, once the lists are ready"
    )
    command.add_argument("--look-back", type=float, metavar="HOURS", help="read less than the last day")
    command.set_defaults(run=_show)
    return parser


def _show(_: Store, options: argparse.Namespace) -> dict[str, Any]:
    showing.show(
        options.data_dir / FOLDER,
        options.handle,
        languages=options.languages.lower().split(","),
        port=options.port,
        look_back_h=options.look_back,
        open_h=options.open_hours,
    )
    return {"ended": True}


def _serve(_: Store, options: argparse.Namespace) -> dict[str, Any]:
    running.serve(options.data_dir / FOLDER, options.port, options.look_back)
    return {"stopped": True}


def _of_store(run: Callable[[Store], dict[str, Any]]) -> Command:
    return lambda store, _: run(store)


def _of_nothing(run: Callable[[], dict[str, Any]]) -> Command:
    return lambda *_: run()


def _of_folder(run: Callable[[Store, Path], dict[str, Any]]) -> Command:
    return lambda store, options: run(store, options.data_dir / FOLDER)
