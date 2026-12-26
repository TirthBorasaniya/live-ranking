"""Results files. Each one names the commit that it was made with, so that it can be made again."""

import json
import os
import platform
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FOLDER = "results"


class NotReproducible(Exception):
    """The code that would make the result is not committed."""


def origin(path: Path) -> dict[str, Any]:
    """Describe the code and the machine that are about to make the result for ``path``.

    ``path`` has to be in the folder ``results`` of the repository. Refuses if anything but earlier results
    has changed since the last commit. It is called before the work starts, so that nobody waits in vain, and
    because the code may change in the meantime.
    """
    path = path.resolve()
    root = path.parent.parent
    if path.parent.name != FOLDER or Path(_git(root, "rev-parse", "--show-toplevel")) != root:
        raise NotReproducible(f"{path} is not in the folder {FOLDER} of the repository")
    if changed := _git(root, "status", "--porcelain", "--", ".", f":(exclude){FOLDER}"):
        raise NotReproducible(f"commit these changes first: {changed}")
    return {
        "commit": _git(root, "rev-parse", "HEAD"),
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} cores",
    }


def write(path: Path, made_with: Mapping[str, Any], result: Mapping[str, Any]) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"made_with": made_with, "result": result}, indent=2, default=str) + "\n")


def _git(root: Path, *arguments: str) -> str:
    run = subprocess.run(["git", *arguments], cwd=root, capture_output=True, text=True)  # noqa: S603, S607
    if run.returncode:
        raise NotReproducible(run.stderr.strip())
    return run.stdout.strip()
