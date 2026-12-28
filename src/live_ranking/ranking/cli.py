"""Command line of the ranker for Bluesky. Prints counts and measures only, never accounts or posts."""

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from live_ranking import logs, results
from live_ranking.events import HourUnavailable
from live_ranking.ranking import choose
from live_ranking.ranking.protocol import Sealed
from live_ranking.storage.store import Store

DATA_VARIABLE: Final = "LIVE_RANKING_DATA_DIR"


class Usage(Exception):
    """The command lacks something that it needs."""


EXPECTED: Final = (Usage, Sealed, HourUnavailable, results.NotReproducible)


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


def _shared_likes(store: Store, _options: argparse.Namespace) -> dict[str, Any]:
    return choose.shared_likes(store)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bluesky-ranker", description=__doc__)
    data = os.environ.get(DATA_VARIABLE)
    parser.add_argument(
        "--data-dir", type=Path, default=Path(data) if data else None, help=f"default: {DATA_VARIABLE}"
    )
    parser.add_argument("--write", type=Path, metavar="FILE", help="also write the result to this file")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run, text in (
        ("shared-likes", _shared_likes, "choose how to follow people who liked the same posts (1 hour)"),
    ):
        commands.add_parser(name, help=text, description=text).set_defaults(run=run)
    return parser
