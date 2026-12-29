"""Keeps a copy of the live state on disk, from which it can go on after a restart.

An hour is written once, when it is over. What changes later, undone likes and deleted posts, is little and is
written anew each time, like the current hour. The list of files is replaced last, so an interrupted copy
leaves the one before it as it was.
"""

import json
import os
from collections.abc import Mapping
from dataclasses import fields
from pathlib import Path
from typing import Any, Final

import numpy as np

from live_ranking.live import posts, reactions
from live_ranking.live.news import Languages
from live_ranking.live.state import State
from live_ranking.ranking.events import NEVER
from live_ranking.ranking.protocol import HOUR_US

LIST: Final = "state.json"
# These columns follow from others, or change after the hour.
_LEFT_OUT: Final = frozenset({"begin_us", "ended", "gone", "gone_us", "until_us"})

type Part = reactions.Part | posts.Part


def save(state: State, folder: Path) -> int:
    """Write a copy, or bring the one in the folder up to date. Returns the number of bytes written."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    listed: list[tuple[str, int, str]] = []
    changes: dict[str, Any] = {}
    written = 0
    for kind, parts in _parts(state).items():
        hours = [part.begin_us for part in parts]
        for number, part in enumerate(parts):
            over = part.begin_us + HOUR_US <= state.known_us and hours.count(part.begin_us) == 1
            name = f"{kind}-{part.begin_us}" + ("" if over else f"-{state.known_us}-{number}")
            listed.append((kind, part.begin_us, name))
            if not over or not (folder / f"{name}.npz").exists():
                columns = {f.name: getattr(part, f.name) for f in fields(part) if f.name not in _LEFT_OUT}
                written += _write(folder / f"{name}.npz", columns)
            changes[f"{name}-rows"], changes[f"{name}-at_us"] = _ended(part)
    changed = f"changes-{state.known_us}"
    written += _write(folder / f"{changed}.npz", changes)
    several = {
        kind: [[*pair, sorted(records)] for pair, records in each.several.items()]
        for kind, each in (("likes", state.likes), ("reposts", state.reposts))
    }
    about = {
        "known_us": state.known_us,
        "languages": state.languages.known,
        "parts": listed,
        "changes": changed,
        "several": several,
    }
    draft = folder / f"{LIST}.new"
    draft.write_text(json.dumps(about))
    draft.replace(folder / LIST)
    for old in folder.glob("*.npz"):
        if old.stem not in {changed, *(name for *_, name in listed)}:
            old.unlink()
    return written


def load(folder: Path) -> State:
    """Return the state that was saved. It goes on at its ``known_us``."""
    about = json.loads((folder / LIST).read_text())
    state = State()
    state.known_us, state.languages = about["known_us"], Languages(about["languages"])
    parts = _parts(state)
    with np.load(folder / f"{about['changes']}.npz") as changes:
        for kind, begin_us, name in about["parts"]:
            with np.load(folder / f"{name}.npz") as columns:
                known = dict(columns)
            rows, at_us = changes[f"{name}-rows"], changes[f"{name}-at_us"]
            if kind == "posts":
                until_us = np.full(len(known["posts"]), NEVER)
                until_us[rows] = at_us
                parts[kind].append(posts.Part(begin_us, until_us=until_us, **known))
            else:
                ended = np.zeros(len(known["since"]), bool)
                ended[rows] = True
                parts[kind].append(reactions.Part(begin_us, ended=ended, gone=rows, gone_us=at_us, **known))
    for kind, each in (("likes", state.likes), ("reposts", state.reposts)):
        each.several = {(reader, post): set(records) for reader, post, records in about["several"][kind]}
    return state


def _parts(state: State) -> dict[str, list[Any]]:
    return {"likes": state.likes.parts, "reposts": state.reposts.parts, "posts": state.posts.parts}


def _ended(part: Part) -> tuple[Any, Any]:
    if isinstance(part, reactions.Part):
        return part.gone, part.gone_us
    rows = np.flatnonzero(part.until_us != NEVER)
    return rows, part.until_us[rows]


def _write(path: Path, columns: Mapping[str, Any]) -> int:
    """Write a file under another name first, so that no half of it can be taken for the whole."""
    draft = path.with_suffix(".new")
    with draft.open("wb") as file:
        np.savez(file, **columns)
        file.flush()
        os.fsync(file.fileno())
    draft.replace(path)
    return path.stat().st_size
