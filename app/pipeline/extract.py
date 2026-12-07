"""Grab the frame at each capture time, and make review thumbnails.

Frames normally come from the local video. For a YouTube job they can come
from a Stream instead -- the full-resolution video, read straight from
YouTube with range requests -- while the local file is only the small copy
the scan ran on. A frame the stream fails to give is taken from the local
file, so a capture is never lost to a network hiccup, only lower in
resolution (listed in `stats["lowres"]`)."""
from __future__ import annotations

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PIL import Image

from app.pipeline import tunables as T

if TYPE_CHECKING:
    from app.sources.youtube import Stream

GRAB_TIMEOUT_SECONDS = 60
# Grabs from YouTube at once: more only invites throttling.
STREAM_WORKERS = 4
STREAM_ATTEMPTS = 2


def grab_frame(input_args: list[str], ts: float, out_path: Path) -> bool:
    try:
        subprocess.run(
            # -pix_fmt yuvj420p: ffmpeg's JPEG encoder refuses limited-range
            # video (nearly everything) without it.
            ["ffmpeg", "-y", "-nostdin", "-v", "error", "-ss", f"{ts:.3f}", *input_args,
             "-frames:v", "1", "-pix_fmt", "yuvj420p", "-q:v", str(T.JPEG_QUALITY), "-threads", "1", str(out_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True, timeout=GRAB_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return False
    return out_path.is_file() and out_path.stat().st_size > 0


def extract_frames_bulk(video_path: str, timestamps: list[float], out_dir: Path, max_workers: int,
                        on_progress: Callable[[int, int], None] | None = None,
                        stream: "Stream | None" = None, stats: dict | None = None) -> list[Path | None]:
    """Extract each capture frame with its own ffmpeg process, parallelized
    with a thread pool. (A single-pass 'select'-filter extraction was tried
    to amortize ffmpeg startup cost but silently produced wrong frame counts
    on real recordings; per-frame extraction is the reliable path.)

    With a stream, each frame is read from it first (see the module
    docstring) and from video_path only when that fails.

    Returns one entry per timestamp: the frame's path, or None where that
    grab failed -- a rare per-frame failure just drops that candidate."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_paths = [out_dir / f"frame_{i:05d}.jpg" for i in range(len(timestamps))]
    lock = threading.Lock()
    done = [0]
    lowres: list[int] = []

    def grab(args: tuple[float, Path]) -> None:
        ts, out_path = args
        got = False
        if stream is not None:
            for _ in range(STREAM_ATTEMPTS):
                if grab_frame(stream.ffmpeg_input(), ts, out_path):
                    got = True
                    break
        if not got:
            got = grab_frame(["-i", video_path], ts, out_path)
            if got and stream is not None:
                with lock:
                    lowres.append(out_paths.index(out_path))
        with lock:
            done[0] += 1
            count = done[0]
        if on_progress is not None:
            on_progress(count, len(timestamps))

    workers = max(1, max_workers) if stream is None else max(1, min(max_workers, STREAM_WORKERS))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(grab, zip(timestamps, out_paths)))

    if stats is not None:
        # Which frames came from the local copy instead of the stream.
        stats["lowres"] = sorted(lowres)
    return [p if p.is_file() and p.stat().st_size > 0 else None for p in out_paths]


def make_thumbnail(source: Path, target: Path) -> None:
    with Image.open(source) as image:
        image = image.convert("RGB")
        ratio = T.THUMB_WIDTH / image.width
        if ratio < 1:
            image = image.resize((T.THUMB_WIDTH, max(1, round(image.height * ratio))), Image.LANCZOS)
        image.save(target, "JPEG", quality=80, optimize=True)


def match_size(path: Path, size: tuple[int, int]) -> None:
    """Scale a frame to `size`, so a low-resolution fallback has the same
    dimensions as the captures around it (decks assume one slide size)."""
    with Image.open(path) as image:
        if image.size == size:
            return
        image = image.convert("RGB").resize(size, Image.LANCZOS)
    image.save(path, "JPEG", quality=95)
