"""Command line of the ads module. Prints counts and measures only, never single ads or viewers."""

import argparse
import json
import os
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ad_bidding import bidding, compare, dataset, events, final, leak, speed
from live_ranking import logs, results
from live_ranking.features import parity, stream
from live_ranking.serving import load

DATA_VARIABLE = "AD_BIDDING_DATA"
EXPECTED = (
    dataset.DataProblem, results.NotReproducible, stream.JobFailed, parity.Unproven, load.Failed,
    final.Refused, OSError,
)  # fmt: skip


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command. Returns 0 on success and 1 if it could not do its work."""
    options = _parser().parse_args(argv)
    log = logs.set_up()
    try:
        if options.data_dir is None:
            raise dataset.DataProblem(f"give --data-dir or set {DATA_VARIABLE}")
        origin = results.origin(options.write) if options.write else None
        result = options.run(options)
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


def _fetch(options: argparse.Namespace) -> dict[str, Any]:
    return {"files": len(dataset.FILES), "bytes": dataset.fetch(options.data_dir / "raw")}


def _load(options: argparse.Namespace) -> dict[str, Any]:
    dataset.fetch(options.data_dir / "raw")
    counts = dataset.store(options.data_dir / "raw", options.data_dir / "ads")
    if wrong := dataset.differences(counts):
        raise dataset.DataProblem("; ".join(wrong))
    return {"logged": counts, "as_published": True}


def _leak(options: argparse.Namespace) -> dict[str, Any]:
    return leak.report(options.data_dir / "ads")


def _compare(options: argparse.Namespace) -> dict[str, Any]:
    return compare.run(options.data_dir / "ads")


def _strategies(options: argparse.Namespace) -> dict[str, Any]:
    return bidding.run(options.data_dir / "ads")


def _speed(options: argparse.Namespace) -> dict[str, Any]:
    return speed.run(options.data_dir / "ads")


def _rehearse(options: argparse.Namespace) -> dict[str, Any]:
    return final.rehearse(options.data_dir / "ads")


def _test(options: argparse.Namespace) -> dict[str, Any]:
    return final.run(options.data_dir / "ads", options.write)


def _parity(options: argparse.Namespace) -> dict[str, Any]:
    last = options.start + timedelta(days=options.days - 1)
    with dataset.open_training(options.data_dir / "ads") as con:
        con.execute(
            f"CREATE VIEW chosen AS FROM ads WHERE day BETWEEN DATE '{options.start}' AND DATE '{last}'"
        )
        events.prepare(con, "chosen")
        found = parity.check(con, events.DEFINITIONS)
    return {"first_day": options.start.isoformat(), "last_day": last.isoformat()} | found


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ad-bidding", description=__doc__)
    data = os.environ.get(DATA_VARIABLE)
    parser.add_argument(
        "--data-dir", type=Path, default=Path(data) if data else None, help=f"default: {DATA_VARIABLE}"
    )
    parser.add_argument("--write", type=Path, metavar="FILE", help="also write the result to this file")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run, text in (
        ("fetch", _fetch, "download the logs (1.3 GB) and check them"),
        ("load", _load, "turn the logs into Parquet files and compare them with the published counts"),
        ("leak", _leak, "show what the user tags know about the clicks"),
        ("compare", _compare, "compare click models on days before the test, and choose one (4 minutes)"),
        ("strategies", _strategies, "compare ways to bid on days before the test, and choose one"),
        ("speed", _speed, "measure how long a bid takes, from the request to the answer, under load"),
        ("rehearse", _rehearse, "do the final test on the last training days (4 minutes)"),
        ("test", _test, "open the test days, once, for click models and bids (needs --write)"),
    ):
        commands.add_parser(name, help=text, description=text).set_defaults(run=run)
    text = "compute the features of some training days with both engines and compare every value"
    command = commands.add_parser("parity", help=text, description=text)
    command.add_argument("--start", type=date.fromisoformat, required=True, metavar="DATE")
    command.add_argument("--days", type=int, default=1)
    command.set_defaults(run=_parity)
    return parser
