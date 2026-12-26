"""Reads and checks the definition file."""

import math
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Any, Final

WHOLE: Final = ("count", "sum")
COMBINATIONS: Final = (*WHOLE, "fading", "since")
# A request looks at every step of a window, so a window should not have more than it needs.
MAX_STEPS: Final = 400
UNITS_US: Final = {"s": 1_000_000, "m": 60_000_000, "h": 3_600_000_000, "d": 86_400_000_000}
RESERVED: Final = frozenset({"id", "event", "time_us", "counted_us", "sign"})
_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")
_LENGTH: Final = re.compile(r"([1-9][0-9]*)([smhd])")
_REQUIRED: Final = {"name", "event", "per", "windows", "combine"}
_OPTIONAL: Final = {"value", "half_life", "default"}


class BadDefinition(ValueError):
    """The definition file asks for something that the engines cannot compute."""


@dataclass(frozen=True, slots=True)
class Feature:
    """One number per request: the events of a kind with the same keys, combined over a window.

    ``count`` counts them. ``sum`` adds up their ``value``, a whole number. ``fading`` counts them too, but an
    event loses half of its weight every ``half_life``, step by step. ``since`` is the number of seconds since
    the last one.
    """

    name: str
    event: str
    per: tuple[str, ...]
    combine: str
    step_us: int
    steps: int
    value: str | None = None
    half_life_us: int | None = None
    default: float | None = None

    @property
    def weights(self) -> tuple[float, ...]:
        """The weight of an event by its age in steps. The current step has the age 0."""
        if self.half_life_us is None:
            return (1.0,) * (self.steps + 1)
        return tuple(0.5 ** (age * self.step_us / self.half_life_us) for age in range(self.steps + 1))

    @property
    def whole(self) -> bool:
        return self.combine in WHOLE


@dataclass(frozen=True, slots=True)
class Group:
    """Features of the same event with the same keys. They share their state."""

    event: str
    per: tuple[str, ...]
    features: tuple[Feature, ...]


@dataclass(frozen=True, slots=True)
class Definitions:
    features: tuple[Feature, ...]

    @classmethod
    def load(cls, path: Path) -> "Definitions":
        with path.open("rb") as file:
            return cls.parse(tomllib.load(file))

    @classmethod
    def parse(cls, content: Mapping[str, Any]) -> "Definitions":
        if set(content) != {"feature"}:
            raise BadDefinition('the file may only hold "[[feature]]" entries')
        features = [feature for entry in content["feature"] for feature in _features(entry)]
        names = [feature.name for feature in features]
        if twice := {name for name in names if names.count(name) > 1}:
            raise BadDefinition(f"defined twice: {', '.join(sorted(twice))}")
        return cls(tuple(features))

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(sorted({key for feature in self.features for key in feature.per}))

    @property
    def values(self) -> tuple[str, ...]:
        return tuple(sorted({feature.value for feature in self.features if feature.value}))

    @property
    def groups(self) -> tuple[Group, ...]:
        def shared(feature: Feature) -> tuple[str, tuple[str, ...]]:
            return feature.event, feature.per

        ordered = sorted(self.features, key=shared)
        return tuple(Group(*key, tuple(members)) for key, members in groupby(ordered, shared))

    def plan(self) -> dict[str, Any]:
        """The checked definitions for the streaming engine, with all lengths and weights worked out."""
        return {
            "keys": self.keys,
            "values": self.values,
            "groups": [
                {
                    "event": group.event,
                    "per": [self.keys.index(key) for key in group.per],
                    "features": [
                        {
                            "name": feature.name,
                            "combine": feature.combine,
                            "stepUs": feature.step_us,
                            "steps": feature.steps,
                            "value": self.values.index(feature.value) if feature.value else -1,
                            "weights": feature.weights if feature.combine == "fading" else [],
                            "initial": feature.default,
                        }
                        for feature in group.features
                    ],
                }
                for group in self.groups
            ],
        }


def _features(entry: Mapping[str, Any]) -> list[Feature]:
    name = str(entry.get("name", "?"))

    def fail(reason: str) -> BadDefinition:
        return BadDefinition(f"feature {name}: {reason}")

    if missing := _REQUIRED - set(entry):
        raise fail(f"lacks {', '.join(sorted(missing))}")
    if unknown := set(entry) - _REQUIRED - _OPTIONAL:
        raise fail(f"has the unknown setting {', '.join(sorted(unknown))}")
    if not isinstance(entry["per"], list) or not isinstance(entry["windows"], dict):
        raise fail('"per" is a list, and "windows" a table')
    combine, value, per = entry["combine"], entry.get("value"), tuple(entry["per"])
    for word in (name, entry["event"], *per, *([value] if value is not None else [])):
        if not isinstance(word, str) or not _NAME.fullmatch(word):
            raise fail(f"{word!r} is not a name of lower-case letters, digits and underscores")
    if RESERVED & {*per, value}:
        raise fail("a key or value has a reserved name")
    if combine not in COMBINATIONS:
        raise fail(f"combine is one of {', '.join(COMBINATIONS)}")
    if not per or len(set(per)) < len(per):
        raise fail("needs one or more different keys")
    if (value is not None) != (combine == "sum"):
        raise fail('"value" belongs to "sum"')
    if ("half_life" in entry) != (combine == "fading"):
        raise fail('"half_life" belongs to "fading"')
    default = entry.get("default")
    if default is not None and type(default) not in ((int,) if combine in WHOLE else (int, float)):
        raise fail("the default does not fit the combination")
    if default is not None and not math.isfinite(default):
        raise fail("the default is not finite")
    if not entry["windows"]:
        raise fail("needs a window")
    features = []
    for window, step in entry["windows"].items():
        try:
            window_us, step_us = _length(window), _length(step)
            half_life_us = _length(entry["half_life"]) if "half_life" in entry else None
        except ValueError as error:
            raise fail(str(error)) from None
        if window_us % step_us or window_us // step_us > MAX_STEPS:
            raise fail(f"the window {window} is not made of 1 to {MAX_STEPS} steps of {step}")
        features.append(
            Feature(
                f"{name}_{window}",
                entry["event"],
                per,
                combine,
                step_us,
                window_us // step_us,
                value,
                half_life_us,
                default,
            )
        )
    return features


def _length(text: Any) -> int:
    match = _LENGTH.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"{text!r} is not a length such as 5m, 1h or 7d")
    return int(match[1]) * UNITS_US[match[2]]
