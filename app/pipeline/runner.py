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
    # From an "all levels" run: {level: {"build": bool, "start": float}} for
    # each level of levels.LADDER that keeps this slide; None otherwise.
    levels: dict[str, dict] | None = None


@dataclass
class Result:
    width: int
    height: int
    fps: float
    duration_sec: float
    slides: list[Slide] = field(default_factory=list)
    # How each stage narrowed things down -- shown in the UI and the log.
    counts: dict[str, int] = field(default_factory=dict)
    # Whether the slides carry every level's membership (Slide.levels).
    all_levels: bool = False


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
                  full_resolution: "Callable[[], Path | Stream | None] | None" = None,
                  all_levels: bool = False) -> Result:
    """reuse_scan: use the timeline and motion map a previous run saved,
    when both are there, instead of scanning again. detect_choice: the
    job's detection level (levels.py), applied on top of the tunables for
    this run. full_resolution: where to capture full-resolution frames
    from, when video_path is only a low-resolution copy -- a local file
    (the full video, downloaded while the copy was scanned) or a Stream
    (see extract.py); asked just before extraction, and may block until
    that download is done. all_levels: capture for every level of
    levels.LADDER at once (only for a plain detect_choice, levels.is_plain),
    so the job can later switch level without running again; the slides of
    detect_choice's level are the ones a run at that level alone gives."""
    with levels.applied(None):
        # The calibrated values, whatever the caller left in tunables: what
        # the scan and the noise filter's density are judged at.
        return _process(video_path, out_dir, scan_workers, extract_workers, report, log,
                        reuse_scan, detect_choice, full_resolution,
                        all_levels and levels.is_plain(detect_choice))


def _process(video_path: Path, out_dir: Path, scan_workers: int, extract_workers: int, report: Report,
             log: Callable[[str], None], reuse_scan: bool, detect_choice: dict | None,
             full_resolution: "Callable[[], Path | Stream | None] | None", all_levels: bool) -> Result:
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

    if all_levels:
        return _all_levels(video_path, out_dir, extract_workers, report, log, full_resolution,
                           timeline, base_cuts, motion, info, reuse, detect_choice)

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

    grabbed, lowres = _extract(video_path, out_dir, timestamps, extract_workers, report, log, full_resolution)
    present = [i for i, path in enumerate(grabbed) if path is not None]

    report(STAGE_FILTERING, 0.0)
    frame_paths = [grabbed[i] for i in present]
    kept = [present[k] for k in dedupe.filter_duplicates(frame_paths)]  # type: ignore[arg-type]
    log(f"{len(kept)}/{len(present)} kept after duplicate filtering")

    slides_dir = out_dir / SLIDES_DIR
    thumbs_dir = out_dir / THUMBS_DIR
    slides_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    result = Result(width=info.width, height=info.height, fps=info.fps, duration_sec=duration_sec)
    _size_from(result, grabbed[kept[0]] if kept else None)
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
    shutil.rmtree(out_dir / WORK_DIR, ignore_errors=True)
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


def _size_from(result: Result, first: Path | None) -> None:
    """The slides' size is the captures' (a full-resolution stream can be
    larger than the video that was probed)."""
    if first is None:
        return
    with Image.open(first) as image:
        result.width, result.height = image.size


def _extract(video_path: Path, out_dir: Path, timestamps: list[float], extract_workers: int, report: Report,
             log: Callable[[str], None],
             full_resolution: "Callable[[], Path | Stream | None] | None") -> tuple[list[Path | None], set[int]]:
    """Grab the frame at each time into WORK_DIR, from the full-resolution
    video when there is one. Returns one path (or None) per time, and the
    indices that came from the low-resolution copy instead."""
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
    stats: dict = {}
    grabbed = extract.extract_frames_bulk(
        str(capture_path), timestamps, out_dir / WORK_DIR, extract_workers,
        lambda done, total: report(STAGE_EXTRACTING, done / total),
        stream=stream, stats=stats,
    )
    log(f"extracted {sum(1 for path in grabbed if path is not None)}/{len(timestamps)} candidate frames"
        + (f" from the {stream.width}x{stream.height} stream" if stream is not None else ""))
    lowres = set(stats.get("lowres") or [])
    if stream is not None and lowres:
        log(f"{len(lowres)} frame(s) came from the low-resolution copy")
        if stream.width and stream.height:
            for i in lowres:
                path = grabbed[i]
                if path is not None:
                    extract.match_size(path, (stream.width, stream.height))
    return grabbed, lowres


def _all_levels(video_path: Path, out_dir: Path, extract_workers: int, report: Report,
                log: Callable[[str], None], full_resolution: "Callable[[], Path | Stream | None] | None",
                timeline: scan.Timeline, base_cuts: list, motion: np.ndarray, info: probe.VideoInfo,
                reuse: bool, detect_choice: dict | None) -> Result:
    """Capture for every level of levels.LADDER in one go. Each level plans
    its captures as a run at that level would; the frames of all of them
    are grabbed once (a time two levels share is grabbed once), and then
    each level filters duplicates and marks build steps over its own
    captures, exactly as its own run would. A slide is any capture some
    level keeps, tagged with the levels that keep it (Slide.levels): the
    job shows the slides of its current level and can switch to another
    without running again."""
    duration_sec = info.duration_sec
    active = levels.level_of(detect_choice)
    # Resolved first, from the calibrated values (see levels.set_values).
    values = {level: levels.resolve({"level": level}) for level in levels.LADDER}
    plans: dict[str, tuple[list, list[float], dict[str, int]]] = {}
    for level in levels.LADDER:
        levels.set_values(values[level])
        plans[level] = detect.plan_captures(scan.candidates_from_timeline(timeline), duration_sec,
                                            density_cuts=base_cuts)
        log(f"level {level}: {len(plans[level][0])} capture(s) planned")

    def key(t: float) -> float:
        return round(t, 3)

    times = sorted({key(t) for _, planned, _ in plans.values() for t in planned})
    log(f"all levels: {len(times)} distinct frame(s) to capture")
    grabbed, lowres = _extract(video_path, out_dir, times, extract_workers, report, log, full_resolution)
    frame_at = dict(zip(times, grabbed))
    lowres_at = {times[i] for i in lowres}

    report(STAGE_FILTERING, 0.0)
    # level -> [(capture time, scene)] it keeps, in order.
    kept_by_level: dict[str, list[tuple[float, dict]]] = {}
    for level in levels.LADDER:
        levels.set_values(values[level])
        scenes, planned, _ = plans[level]
        present = [i for i, t in enumerate(planned) if frame_at.get(key(t)) is not None]
        paths = [frame_at[key(planned[i])] for i in present]
        kept = [present[k] for k in dedupe.filter_duplicates(paths)]  # type: ignore[arg-type]
        kept_by_level[level] = [(key(planned[i]), scenes[i]) for i in kept]
        log(f"level {level}: {len(kept)}/{len(present)} kept after duplicate filtering")

    slides_dir = out_dir / SLIDES_DIR
    thumbs_dir = out_dir / THUMBS_DIR
    slides_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    slide_times = sorted({t for kept in kept_by_level.values() for t, _ in kept})
    result = Result(width=info.width, height=info.height, fps=info.fps, duration_sec=duration_sec, all_levels=True)
    _size_from(result, frame_at[slide_times[0]] if slide_times else None)
    by_time: dict[float, Slide] = {}
    for n, t in enumerate(slide_times, start=1):
        name = slide_name(n)
        source = frame_at[t]
        assert source is not None
        source.replace(slides_dir / name)
        extract.make_thumbnail(slides_dir / name, thumbs_dir / name)
        by_time[t] = Slide(n=n, file=name, start_sec=0.0, captured_sec=t, energy=0.0, levels={})
        report(STAGE_FILTERING, 0.8 * n / max(1, len(slide_times)))
    shutil.rmtree(out_dir / WORK_DIR, ignore_errors=True)

    # Build steps, per level: whether the next capture completes this one
    # depends on which capture comes next, and that differs between levels.
    # The slide's own fields are the active level's; a slide the active
    # level does not keep takes those of the first level that does.
    named: set[float] = set()
    for done, level in enumerate(sorted(levels.LADDER, key=lambda name: name != active), start=1):
        levels.set_values(values[level])
        chain = [Slide(n=by_time[t].n, file=by_time[t].file, start_sec=round(scene["start_sec"], 3),
                       captured_sec=t, energy=scene["energy"]) for t, scene in kept_by_level[level]]
        mark_build_steps(chain, slides_dir, motion, lambda message, level=level: log(f"level {level}: {message}"))
        for step in chain:
            slide = by_time[step.captured_sec]
            assert slide.levels is not None
            slide.levels[level] = {"build": step.build_step, "start": step.start_sec}
            if step.captured_sec not in named:
                named.add(step.captured_sec)
                slide.start_sec, slide.build_step, slide.energy = step.start_sec, step.build_step, step.energy
        report(STAGE_FILTERING, 0.8 + 0.2 * done / len(levels.LADDER))
    result.slides = [by_time[t] for t in slide_times]

    _, planned, counts = plans[active]
    shown = [slide for slide in result.slides if slide.levels and active in slide.levels]
    result.counts = {
        **counts,
        "extracted": sum(1 for t in planned if frame_at.get(key(t)) is not None),
        "slides": len(shown),
        "build_steps": sum(1 for slide in shown if slide.build_step),
        "lowres_frames": sum(1 for slide in shown if slide.captured_sec in lowres_at),
        "rescanned": 0 if reuse else 1,
        "all_levels_frames": len(times),
    }
    return result
