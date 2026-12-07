"""One video in, one folder of slide images out -- the stages in order.

Progress goes through `report(stage, fraction)`; stage is one of the STAGE_*
names below, and the job model uses the same names as job statuses.
"""
from __future__ import annotations

import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import numpy as np
from PIL import Image

from app.pipeline import builds, crop, dedupe, detect, extract, levels, probe, scan
from app.pipeline import tunables as T

if TYPE_CHECKING:
    from app.sources.youtube import Stream

STAGE_SCANNING = "scanning"
STAGE_EXTRACTING = "extracting"
STAGE_FILTERING = "filtering"

SLIDES_DIR = "slides"
# While a job is cropped to its slide area (Review -> Crop), the uncropped
# captures, so the crop can be changed or undone without the video. slides/
# then holds the cropped copies. Thumbnails are always uncropped: the review
# grid shows the crop -- or a crop being drawn -- on top of them.
SLIDES_FULL_DIR = "slides_full"
CROP_WORKERS = 4
# A slide moved to another frame in Review keeps its detected capture here
# (uncropped), so "back to detected time" needs no video.
SLIDES_DETECTED_DIR = "slides_detected"
THUMBS_DIR = "thumbs"
WORK_DIR = "work"
# The scan's motion map, kept so build detection can be re-run on a finished
# job without its video (see `manage detect-builds`).
MOTION_FILE = "motion.png"
# The scan's per-sample measurements (scan.Timeline), kept so Review can
# re-detect with other thresholds -- and estimate the result live -- without
# decoding the video again.
TIMELINE_FILE = "timeline.npz"

Report = Callable[[str, float], None]


@dataclass
class Slide:
    n: int
    file: str
    start_sec: float
    captured_sec: float
    energy: float
    # Superseded by the next slide, which only adds content to it (an
    # incremental build). Kept on disk and in the review grid, but excluded
    # from decks by default.
    build_step: bool = False


@dataclass
class Result:
    width: int
    height: int
    fps: float
    duration_sec: float
    slides: list[Slide] = field(default_factory=list)
    # How each stage narrowed things down -- shown in the UI and the log.
    counts: dict[str, int] = field(default_factory=dict)


def slide_name(n: int) -> str:
    return f"slide_{n:04d}.jpg"


def reset_output(out_dir: Path, keep_scan: bool = False) -> None:
    for name in (SLIDES_DIR, SLIDES_FULL_DIR, SLIDES_DETECTED_DIR, THUMBS_DIR, WORK_DIR):
        shutil.rmtree(out_dir / name, ignore_errors=True)
    if not keep_scan:
        (out_dir / MOTION_FILE).unlink(missing_ok=True)
        (out_dir / TIMELINE_FILE).unlink(missing_ok=True)


def load_timeline(out_dir: Path) -> scan.Timeline | None:
    path = out_dir / TIMELINE_FILE
    return scan.Timeline.load(path) if path.is_file() else None


def save_motion(motion: np.ndarray, out_dir: Path) -> None:
    Image.fromarray(np.clip(motion * 255, 0, 255).astype(np.uint8)).save(out_dir / MOTION_FILE)


def load_motion(out_dir: Path) -> np.ndarray | None:
    path = out_dir / MOTION_FILE
    if not path.is_file():
        return None
    with Image.open(path) as image:
        return np.asarray(image.convert("L"), dtype=np.float32) / 255.0


def frames_dir(out_dir: Path) -> Path:
    """Where the uncropped captures are: the ones in full-frame coordinates,
    which the motion map lines up with."""
    full = out_dir / SLIDES_FULL_DIR
    return full if full.is_dir() else out_dir / SLIDES_DIR


def crop_record(box: crop.Box, full_width: int, full_height: int) -> dict:
    return {"box": [round(float(value), 4) for value in box], "full_width": full_width, "full_height": full_height}


def recrop(out_dir: Path, names: list[str], box: crop.Box | None) -> tuple[int, int]:
    """Cut slides/ to `box`, or put the full frames back when it is None.
    The first crop moves the captures to slides_full/; removing the crop
    moves them back. Returns the size the slides now have."""
    full_dir, slides_dir = out_dir / SLIDES_FULL_DIR, out_dir / SLIDES_DIR
    if box is None:
        if full_dir.is_dir():
            shutil.rmtree(slides_dir, ignore_errors=True)
            full_dir.rename(slides_dir)
        with Image.open(slides_dir / names[0]) as first:
            return first.size
    if not full_dir.is_dir():
        slides_dir.rename(full_dir)
    slides_dir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=CROP_WORKERS) as pool:
        sizes = list(pool.map(lambda name: crop.crop_image(full_dir / name, slides_dir / name, box), names))
    return sizes[0]


def mark_build_steps(slides: list[Slide], slides_dir: Path, motion: np.ndarray | None,
                     log: Callable[[str], None] = print) -> int:
    """Flag the slides that the next slide completes, and date each completed
    slide from when its first build step appeared. Returns how many were
    flagged."""
    if not T.BUILD_MERGE_ENABLED or len(slides) < 2:
        return 0
    flags, _ = builds.find_build_steps([slides_dir / slide.file for slide in slides], motion)
    chain_start: float | None = None
    for slide, flag in zip(slides, flags):
        slide.build_step = flag
        if flag:
            chain_start = slide.start_sec if chain_start is None else chain_start
        elif chain_start is not None:
            slide.start_sec = chain_start
            chain_start = None
    count = sum(flags)
    if count:
        log(f"{count} slide(s) are build steps of the slide after them (excluded by default)")
    return count


def process_video(video_path: Path, out_dir: Path, scan_workers: int, extract_workers: int,
                  report: Report, log: Callable[[str], None] = print, *,
                  reuse_scan: bool = False, detect_choice: dict | None = None,
                  full_resolution: "Callable[[], Path | Stream | None] | None" = None) -> Result:
    """reuse_scan: use the timeline and motion map a previous run saved,
    when both are there, instead of scanning again. detect_choice: the
    job's detection level (levels.py), applied on top of the tunables for
    this run. full_resolution: where to capture full-resolution frames
    from, when video_path is only a low-resolution copy -- a local file
    (the full video, downloaded while the copy was scanned) or a Stream
    (see extract.py); asked just before extraction, and may block until
    that download is done."""
    with levels.applied(None):
        # The calibrated values, whatever the caller left in tunables: what
        # the scan and the noise filter's density are judged at.
        return _process(video_path, out_dir, scan_workers, extract_workers, report, log,
                        reuse_scan, detect_choice, full_resolution)


def _process(video_path: Path, out_dir: Path, scan_workers: int, extract_workers: int, report: Report,
             log: Callable[[str], None], reuse_scan: bool, detect_choice: dict | None,
             full_resolution: "Callable[[], Path | Stream | None] | None") -> Result:
    timeline = load_timeline(out_dir) if reuse_scan else None
    motion = load_motion(out_dir) if timeline is not None else None
    reuse = timeline is not None and motion is not None
    reset_output(out_dir, keep_scan=reuse)
    info = probe.get_video_info(str(video_path))
    duration_sec = info.duration_sec

    if reuse:
        assert timeline is not None and motion is not None
        base_cuts = scan.candidates_from_timeline(timeline)
        log(f"re-detecting from the saved scan: {len(base_cuts)} candidate slide-cuts")
    else:
        report(STAGE_SCANNING, 0.0)
        scanned = scan.detect_candidates_parallel(
            str(video_path), info, scan_workers, lambda done, total: report(STAGE_SCANNING, done / total)
        )
        timeline, base_cuts, motion = scanned.timeline, scanned.candidates, scanned.motion
        save_motion(motion, out_dir)
        timeline.save(out_dir / TIMELINE_FILE)
        log(f"{len(base_cuts)} candidate slide-cuts over {duration_sec:.0f}s of video")

    # Everything from here runs with the job's own level, if it has one:
    # levels.applied(None) above put the calibrated values back, so nesting
    # the job's choice inside it is the whole override.
    levels.apply(detect_choice)
    interval_sec = levels.interval_of(detect_choice)
    all_cuts = scan.candidates_from_timeline(timeline) if detect_choice else base_cuts
    if detect_choice and not interval_sec:
        log(f"level {detect_choice.get('level')}: {len(all_cuts)} candidate slide-cuts")
    scenes, timestamps, counts = detect.plan_captures(all_cuts, duration_sec, interval_sec, density_cuts=base_cuts)
    if interval_sec:
        log(f"capturing every {interval_sec:g}s: {len(scenes)} frame(s)")
    else:
        if counts["after_noise"] < len(all_cuts):
            log(f"suppressed {len(all_cuts) - counts['after_noise']} candidate(s) in dense noise run(s) "
                "(likely talking-head/dead-air, no slide on screen)")
        log(f"{len(scenes)} slide(s) after transition-burst merging")

    stream = None
    capture_path = video_path
    if full_resolution is not None and timestamps:
        try:
            found = full_resolution()
        except Exception as error:  # noqa: BLE001 -- any failure means: use the local copy
            log(f"full-resolution video unavailable, capturing from the local copy: {error}")
            found = None
        if isinstance(found, Path):
            capture_path = found
            log(f"capturing from the full-resolution download {found.name}")
        else:
            stream = found
    report(STAGE_EXTRACTING, 0.0)
    work_dir = out_dir / WORK_DIR
    stats: dict = {}
    grabbed = extract.extract_frames_bulk(
        str(capture_path), timestamps, work_dir, extract_workers,
        lambda done, total: report(STAGE_EXTRACTING, done / total),
        stream=stream, stats=stats,
    )
    present = [i for i, path in enumerate(grabbed) if path is not None]
    log(f"extracted {len(present)}/{len(scenes)} candidate frames"
        + (f" from the {stream.width}x{stream.height} stream" if stream is not None else ""))
    lowres = set(stats.get("lowres") or [])
    if stream is not None and lowres:
        log(f"{len(lowres)} frame(s) came from the low-resolution copy")
        if stream.width and stream.height:
            for i in lowres:
                if grabbed[i] is not None:
                    extract.match_size(grabbed[i], (stream.width, stream.height))

    report(STAGE_FILTERING, 0.0)
    frame_paths = [grabbed[i] for i in present]
    kept = [present[k] for k in dedupe.filter_duplicates(frame_paths)]
    log(f"{len(kept)}/{len(present)} kept after duplicate filtering")

    slides_dir = out_dir / SLIDES_DIR
    thumbs_dir = out_dir / THUMBS_DIR
    slides_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    width, height = info.width, info.height
    if kept:
        first = grabbed[kept[0]]
        assert first is not None
        with Image.open(first) as image:
            width, height = image.size
    result = Result(width=width, height=height, fps=info.fps, duration_sec=duration_sec)
    for n, index in enumerate(kept, start=1):
        name = slide_name(n)
        source = grabbed[index]
        assert source is not None
        source.replace(slides_dir / name)
        extract.make_thumbnail(slides_dir / name, thumbs_dir / name)
        result.slides.append(Slide(
            n=n, file=name,
            start_sec=round(scenes[index]["start_sec"], 3),
            captured_sec=round(timestamps[index], 3),
            energy=scenes[index]["energy"],
        ))
        report(STAGE_FILTERING, n / max(1, len(kept)))
    shutil.rmtree(work_dir, ignore_errors=True)
    build_steps = mark_build_steps(result.slides, slides_dir, motion, log)

    result.counts = {
        **counts,
        "extracted": len(present),
        "slides": len(kept),
        "build_steps": build_steps,
        "lowres_frames": sum(1 for index in kept if index in lowres),
        "rescanned": 0 if reuse else 1,
    }
    return result
