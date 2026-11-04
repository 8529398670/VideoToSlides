"""Auto-crop: find the one rectangle the slides occupy in the video, so every
capture can be cut down to the slide alone -- no webcam pane, no background.

Recordings that show the slide in a fixed region of the frame (a conference
layout, a slide plus a webcam beside it) keep that region for the whole
video, so one box is found per video. Three signals, all from material the
pipeline already has:

  - where the captures DIFFER from each other: slides change, the background
    around them never does,
  - the scan's motion map (scan.py): a webcam pane moves in most samples and
    is never slide content, even though it differs between captures too
    (the whole rectangle around each moving region is masked),
  - the median capture: slide text rarely reaches the slide's border, so the
    box found from changes is grown out to the straight edge where the slide
    meets the backdrop -- or to the frame's edge, when there is none.

Where the webcam sits ON the slide, the box is shrunk on one side until the
webcam is outside it, as long as most of the slide content survives.

Every threshold is in tunables.py (the "Slide crop" block).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from app.pipeline import builds
from app.pipeline import tunables as T

# (x0, y0, x1, y1) as fractions of the frame's width and height; x1/y1 exclusive.
Box = tuple[float, float, float, float]

# A crop drawn by hand must keep at least this fraction of each side.
MIN_SIDE = 0.05

# Strong edges on lines this close together (at CROP_WIDTH) are one blurred
# border, not a border and another one outside it.
EDGE_RUN = 2


@dataclass
class CropResult:
    box: Box | None
    # Why there is no box, or a note on the one found -- for the job log.
    reason: str


def load_gray(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        gray = image.convert("L")
        height = max(1, round(gray.height * T.CROP_WIDTH / gray.width))
        return np.asarray(gray.resize((T.CROP_WIDTH, height), Image.LANCZOS), dtype=np.float32)


def webcam_mask(motion: np.ndarray | None, shape: tuple[int, int]) -> np.ndarray:
    """Boolean mask, at `shape`, of the webcam pane(s): the bounding rectangle
    of each region of the scan's motion map that moves in at least
    MOTION_MIN_FRACTION of samples. Only the presenter moves -- the wall
    behind them does not -- so the moving pixels alone leave holes and
    ragged edges where the pane's picture still differs between captures."""
    if motion is None:
        return np.zeros(shape, dtype=bool)
    moving = np.asarray(motion, dtype=np.float32) >= T.MOTION_MIN_FRACTION
    panes = np.zeros_like(moving)
    seen = np.zeros_like(moving)
    rows, cols = moving.shape
    for y, x in zip(*np.nonzero(moving)):
        if seen[y, x]:
            continue
        # Flood the region (8-connected) to find its bounding rectangle.
        stack, top, bottom, left, right = [(y, x)], y, y, x, x
        seen[y, x] = True
        while stack:
            cy, cx = stack.pop()
            top, bottom, left, right = min(top, cy), max(bottom, cy), min(left, cx), max(right, cx)
            for ny in range(max(0, cy - 1), min(rows, cy + 2)):
                for nx in range(max(0, cx - 1), min(cols, cx + 2)):
                    if moving[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        panes[top:bottom + 1, left:right + 1] = True
    resized = Image.fromarray(panes.astype(np.uint8) * 255).resize((shape[1], shape[0]), Image.NEAREST)
    return builds.grow(np.asarray(resized) > 0, builds.MASK_GROW_PX)


def _trimmed_extent(mass: np.ndarray) -> tuple[int, int]:
    """First and last+1 index holding `mass`, without the CROP_TRIM of it at
    each end that lies apart from the rest (a stray cursor or speckle far
    from the slide). Mass touching the middle is kept whole, so the tops of
    a title's letters are not cut off."""
    cumulative = np.cumsum(mass)
    total = cumulative[-1]
    lo = int(np.searchsorted(cumulative, total * T.CROP_TRIM, side="left"))
    hi = min(len(mass), int(np.searchsorted(cumulative, total * (1 - T.CROP_TRIM), side="left")) + 1)
    while lo > 0 and mass[lo - 1] > 0:
        lo -= 1
    while hi < len(mass) and mass[hi] > 0:
        hi += 1
    return lo, hi


def _edge_strength(lines: np.ndarray, cam: np.ndarray) -> np.ndarray:
    """For each boundary between line i-1 and i (index i, 1..n-1): the
    fraction of the span that is a strong step in luma. Webcam pixels don't
    count either way. `lines` and `cam` are (n, span); index 0 is never an
    edge."""
    step = np.abs(np.diff(lines, axis=0)) > T.CROP_EDGE_THRESH
    valid = ~(cam[1:] | cam[:-1])
    strength = (step & valid).sum(axis=1) / np.maximum(1, valid.sum(axis=1))
    return np.concatenate([[0.0], strength])


def _snap(median: np.ndarray, cam: np.ndarray, content: np.ndarray, start: int, end: int, span: slice,
          size: int) -> tuple[int, int]:
    """Grow [start, end) along axis 0 out to the slide's border: the first
    strong straight edge with no slide content beyond it. From there, look
    CROP_SNAP_FRAC further for another such edge and take the outermost --
    the top of a static header bar rather than its bottom. With no edge the
    slide runs on to the frame's edge (a full-frame slide, or one on a
    backdrop of its own colour). Never into the webcam."""
    cam_lines = cam[:, span]
    strength = _edge_strength(median[:, span], cam_lines)
    blocked = cam_lines.mean(axis=1) > T.CROP_CAM_BLOCK
    filled = content[:, span].mean(axis=1)
    window = max(1, round(T.CROP_SNAP_FRAC * size))

    def border(boundary: int, beyond: int) -> bool:
        """The boundary between two lines is the slide's border."""
        return strength[boundary] >= T.CROP_EDGE_SPAN and filled[beyond] < T.CROP_EDGE_CLEAR

    def grow(first: int, step: int) -> int:
        """Walk outward from line `first` by `step` (-1 up/left, +1 down/right);
        returns the last line inside the slide."""
        line, edge = first, None
        while 0 <= line + step < size and not blocked[line + step]:
            boundary = max(line, line + step)  # strength[i] is between i-1 and i
            if border(boundary, line + step):
                if edge is None:
                    edge, limit = line, line + step * window
                elif abs(line - last) > EDGE_RUN:
                    edge = line
                # A border blurred over neighbouring lines is one border; its
                # inner side is kept, so no sliver of backdrop is.
                last = line
            if edge is not None and (line + step - limit) * step > 0:
                break
            line += step
        return line if edge is None else edge

    return grow(start, -1), grow(end - 1, 1) + 1


def _exclude_cam(box: tuple[int, int, int, int], cam: np.ndarray, content: np.ndarray) -> tuple[tuple[int, int, int, int], bool]:
    """Shrink the box on one side until no webcam pixel is inside. Of the
    sides that keep (nearly) the most slide content, the one losing the least
    area wins: a full-frame slide with a webcam in its corner loses the
    empty strip under the text, not the column its text starts in. Returns
    the box and whether the webcam is still inside it."""
    x0, y0, x1, y1 = box
    inside = cam[y0:y1, x0:x1]
    if not inside.any():
        return box, False
    ys, xs = np.nonzero(inside)
    cx0, cx1, cy0, cy1 = x0 + xs.min(), x0 + xs.max() + 1, y0 + ys.min(), y0 + ys.max() + 1
    candidates = [(x0, y0, cx0, y1), (cx1, y0, x1, y1), (x0, y0, x1, cy0), (x0, cy1, x1, y1)]
    total = int(content[y0:y1, x0:x1].sum())
    clear = [(a, b, c, d) for a, b, c, d in candidates if c - a >= 2 and d - b >= 2 and not cam[b:d, a:c].any()]
    kept = {candidate: int(content[candidate[1]:candidate[3], candidate[0]:candidate[2]].sum()) for candidate in clear}
    if not clear or max(kept.values()) < T.CROP_MIN_KEEP * total:
        return box, True
    near_best = [c for c in clear if kept[c] >= T.CROP_KEEP_SLACK * max(kept.values())]
    return max(near_best, key=lambda c: (c[2] - c[0]) * (c[3] - c[1])), False


def find_slide_box(frame_paths: list[Path], motion: np.ndarray | None = None) -> CropResult:
    """The slide's rectangle in these captures (all from one video), or None
    with the reason when it can't be told or isn't worth cropping. `motion`
    is the scan's map (runner.load_motion); None means no webcam is known."""
    if len(frame_paths) < 2:
        return CropResult(None, "needs at least two slides to compare")
    step = max(1, len(frame_paths) // T.CROP_MAX_FRAMES)
    frames = np.stack([load_gray(path) for path in frame_paths[::step][: T.CROP_MAX_FRAMES]])
    _, height, width = frames.shape
    cam = webcam_mask(motion, (height, width))

    content = ((frames.max(axis=0) - frames.min(axis=0)) > T.CROP_CHANGE_THRESH) & ~cam
    if content.mean() < T.CROP_MIN_CONTENT:
        return CropResult(None, "the slides barely differ from each other")
    y0, y1 = _trimmed_extent(content.sum(axis=1))
    x0, x1 = _trimmed_extent(content.sum(axis=0))

    median = np.median(frames, axis=0)

    def snap(x0: int, y0: int, x1: int, y1: int) -> tuple[tuple[int, int, int, int], bool]:
        y0, y1 = _snap(median, cam, content, y0, y1, slice(x0, x1), height)
        x0, x1 = _snap(median.T, cam.T, content.T, x0, x1, slice(y0, y1), width)
        return _exclude_cam((x0, y0, x1, y1), cam, content)

    box, overlapping = snap(x0, y0, x1, y1)
    if not overlapping:
        # A webcam on the slide stops the box growing along it; once it is cut
        # away (a strip below it, say), the sides it blocked can grow on.
        box, overlapping = snap(*box)
    x0, y0, x1, y1 = box

    area = (x1 - x0) * (y1 - y0) / (width * height)
    if area < T.CROP_MIN_AREA:
        return CropResult(None, f"the slide area found is too small ({area:.0%} of the frame)")
    if area > T.CROP_MAX_AREA:
        return CropResult(None, "the slides already fill the frame")
    box = (float(x0 / width), float(y0 / height), float(x1 / width), float(y1 / height))
    note = f"slide area is {area:.0%} of the frame"
    if overlapping:
        note += "; the webcam overlaps it too much to cut away"
    return CropResult(box, note)


def parse_box(raw: object) -> Box:
    """A box sent by the browser, checked and clamped to the frame. Raises
    ValueError with a message that is safe to show."""
    if (not isinstance(raw, list) or len(raw) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in raw)):
        raise ValueError("box must be [x0, y0, x1, y1] as fractions of the frame")
    x0, y0, x1, y1 = (min(1.0, max(0.0, float(v))) for v in raw)
    if x1 - x0 < MIN_SIDE or y1 - y0 < MIN_SIDE:
        raise ValueError("the crop is too small")
    return x0, y0, x1, y1


def pixel_box(box: Box, width: int, height: int) -> tuple[int, int, int, int]:
    """The box in a frame's pixels, on even coordinates (video encoders and
    some viewers dislike odd sizes)."""
    def even(value: float, limit: int) -> int:
        return min(limit, max(0, int(round(value / 2)) * 2))

    x0, y0 = even(box[0] * width, width), even(box[1] * height, height)
    x1, y1 = even(box[2] * width, width), even(box[3] * height, height)
    return x0, y0, max(x0 + 2, x1), max(y0 + 2, y1)


def crop_image(source: Path, target: Path, box: Box) -> tuple[int, int]:
    """Write `source` cut to `box` as a JPEG at `target`; returns its size."""
    with Image.open(source) as image:
        cropped = image.convert("RGB").crop(pixel_box(box, image.width, image.height))
        cropped.save(target, "JPEG", quality=T.CROP_JPEG_QUALITY, subsampling=0)
        return cropped.size
