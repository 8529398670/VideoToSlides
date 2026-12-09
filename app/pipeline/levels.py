"""How hard one job looks for slides: Review -> Find more slides.

A job's `detect` choice is a level, optionally with exact values for a few
knobs, applied on top of the global detection settings (tunables.py, as an
admin set them in Settings) for that job only:

    {"level": "relaxed", "interval_sec": 10, "knobs": {"coarse_diff_thresh": 1.5}}

Levels scale the global values rather than replacing them, so a server tuned
for its own videos stays tuned. "interval" ignores the change detector and
captures a frame every interval_sec seconds: the fallback that always finds
something, for videos where nothing triggers (a large moving webcam, very
slow fades). Duplicate filtering then collapses the repeats.

Everything the knobs touch is read only by the candidate stages (detect.py,
scan.candidates_from_timeline) and duplicate filtering, which is what lets a
saved scan timeline be re-thresholded without decoding the video again.
"""
from __future__ import annotations

import math
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from app.pipeline import tunables as T

STRICT, DEFAULT, RELAXED, LOOSE, INTERVAL = "strict", "default", "relaxed", "loose", "interval"
LEVELS = (STRICT, DEFAULT, RELAXED, LOOSE, INTERVAL)
# The levels an "all levels" run prepares at once (see runner.py), from the
# fewest slides to the most. "interval" is not one: it ignores the detector.
LADDER = (STRICT, DEFAULT, RELAXED, LOOSE)
INTERVAL_MIN_SEC, INTERVAL_MAX_SEC, INTERVAL_DEFAULT_SEC = 2.0, 120.0, 10.0

# knob -> (tunables attribute, type, lowest, highest)
KNOBS: dict[str, tuple[str, type, float, float]] = {
    "coarse_diff_thresh": ("COARSE_DIFF_THRESH", float, 0.2, 50.0),
    "gradual_min_area": ("GRADUAL_MIN_AREA", float, 0.0, 1.0),
    "min_slide_sec": ("MIN_SLIDE_SEC", float, 0.0, 30.0),
    "max_burst_sec": ("MAX_BURST_SEC", float, 0.0, 600.0),
    "noise_filter": ("NOISE_FILTER_ENABLED", bool, 0, 1),
    "noise_min_rate": ("NOISE_MIN_RATE", int, 2, 100),
    "region_min_diff": ("REGION_MIN_DIFF", float, 0.0, 1.0),
}


class DetectError(ValueError):
    """A detect choice that cannot be used. The message is safe to show."""


def _preset(level: str, base: dict[str, Any]) -> dict[str, Any]:
    """The knob values a level means, given the global (base) values."""
    if level == STRICT:
        return {
            "coarse_diff_thresh": base["coarse_diff_thresh"] * 1.5,
            "gradual_min_area": min(1.0, base["gradual_min_area"] * 1.3),
            "min_slide_sec": base["min_slide_sec"] * 1.5,
        }
    if level == RELAXED:
        return {
            "coarse_diff_thresh": base["coarse_diff_thresh"] * 0.6,
            "gradual_min_area": base["gradual_min_area"] * 0.6,
            "min_slide_sec": min(base["min_slide_sec"], 2.0),
            # A run must be denser to count as talking-head noise.
            "noise_min_rate": math.ceil(base["noise_min_rate"] * 1.5),
        }
    if level == LOOSE:
        return {
            "coarse_diff_thresh": base["coarse_diff_thresh"] * 0.35,
            "gradual_min_area": base["gradual_min_area"] * 0.4,
            "min_slide_sec": min(base["min_slide_sec"], 1.5),
            # At thresholds this low a webcam pane fires constantly; unlimited
            # merging would chain its cuts into one endless "transition" that
            # swallows the real slide changes.
            "max_burst_sec": 6.0,
            # Only very dense stretches still count as talking-head noise.
            "noise_min_rate": math.ceil(base["noise_min_rate"] * 3),
            # Many more captures: let near-repeats collapse more readily.
            "region_min_diff": min(1.0, base["region_min_diff"] * 2),
        }
    return {}


def base_values() -> dict[str, Any]:
    """The knobs as the global settings have them right now."""
    return {knob: getattr(T, attribute) for knob, (attribute, _, _, _) in KNOBS.items()}


def clean(raw: Any) -> dict[str, Any]:
    """A detect choice from a client, checked and normalised. Raises
    DetectError."""
    if raw is None:
        return {"level": DEFAULT}
    if not isinstance(raw, dict):
        raise DetectError("detect must be an object")
    level = raw.get("level", DEFAULT)
    if level not in LEVELS:
        raise DetectError(f"level must be one of {', '.join(LEVELS)}")
    choice: dict[str, Any] = {"level": level}
    if level == INTERVAL:
        try:
            seconds = float(raw.get("interval_sec", INTERVAL_DEFAULT_SEC))
        except (TypeError, ValueError):
            raise DetectError("interval_sec must be a number") from None
        if not INTERVAL_MIN_SEC <= seconds <= INTERVAL_MAX_SEC:
            raise DetectError(f"interval_sec must be between {INTERVAL_MIN_SEC:g} and {INTERVAL_MAX_SEC:g}")
        choice["interval_sec"] = seconds
    knobs = raw.get("knobs") or {}
    if not isinstance(knobs, dict):
        raise DetectError("knobs must be an object")
    cleaned: dict[str, Any] = {}
    for knob, value in knobs.items():
        if knob not in KNOBS:
            raise DetectError(f"unknown knob {knob!r}")
        if value is None:
            continue
        _, kind, lowest, highest = KNOBS[knob]
        if kind is bool:
            if not isinstance(value, bool):
                raise DetectError(f"{knob} must be true or false")
            cleaned[knob] = value
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise DetectError(f"{knob} must be a number")
        if not lowest <= value <= highest:
            raise DetectError(f"{knob} must be between {lowest:g} and {highest:g}")
        cleaned[knob] = int(round(value)) if kind is int else float(value)
    if cleaned:
        choice["knobs"] = cleaned
    return choice


def resolve(choice: dict[str, Any] | None) -> dict[str, Any]:
    """Every knob's value for this choice: global value, then the level's
    preset, then the exact knobs. Reads the tunables as they are now, so
    call it outside applied(), never inside."""
    choice = choice or {"level": DEFAULT}
    values = base_values()
    values.update(_preset(choice.get("level", DEFAULT), values))
    values.update(choice.get("knobs") or {})
    for knob, (_, kind, _, _) in KNOBS.items():
        values[knob] = kind(values[knob]) if kind is not float else round(float(values[knob]), 4)
    return values


def level_of(choice: dict[str, Any] | None) -> str:
    return (choice or {}).get("level", DEFAULT)


def is_plain(choice: dict[str, Any] | None) -> bool:
    """A level on the ladder with no knobs pinned: one an "all levels" run
    prepares, so a job that has them can switch to it without running."""
    return level_of(choice) in LADDER and not (choice or {}).get("knobs")


def interval_of(choice: dict[str, Any] | None) -> float | None:
    if not choice or choice.get("level") != INTERVAL:
        return None
    return float(choice.get("interval_sec", INTERVAL_DEFAULT_SEC))


def apply(choice: dict[str, Any] | None) -> None:
    """Set the tunables for this choice -- in a worker, which handles one job."""
    set_values(resolve(choice))


def set_values(values: dict[str, Any]) -> None:
    """Set the tunables to knob values resolve() worked out. Resolve every
    level first and then set them one after another: resolve() reads the
    tunables, so resolving after a set would scale the last level's values."""
    for knob, value in values.items():
        setattr(T, KNOBS[knob][0], value)


_lock = threading.Lock()


@contextmanager
def applied(choice: dict[str, Any] | None) -> Iterator[None]:
    """apply() for the length of a block, then put the values back -- for
    the server's preview, which shares tunables with other requests. The
    knobs are read by nothing else in the server process."""
    with _lock:
        saved = {attribute: getattr(T, attribute) for attribute, _, _, _ in KNOBS.values()}
        try:
            apply(choice)
            yield
        finally:
            for attribute, value in saved.items():
                setattr(T, attribute, value)
