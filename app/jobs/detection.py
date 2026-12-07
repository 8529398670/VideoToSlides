"""Review -> Find more slides: estimate what another detection choice
would find, from the job's saved scan, without touching the job."""
from __future__ import annotations

from typing import Any

from app.core.config import Config
from app.jobs import files
from app.models import jobs
from app.pipeline import detect, levels, runner, scan

# Capture times sent back for the timeline strip; more is not drawable.
MAX_TIMES = 2000


def preview(cfg: Config, job: jobs.Job, choice: dict[str, Any]) -> dict[str, Any]:
    """{available, estimate, values, times}. estimate counts captures before
    duplicate filtering, which only ever lowers it. available is False when
    the job has no saved scan (it ran before scans were kept): applying the
    choice then scans the video again, and there is nothing to estimate from."""
    duration = float(job.duration_sec or 0)
    interval = levels.interval_of(choice)
    timeline = None if interval else runner.load_timeline(files.job_dir(cfg, job.id))
    with levels.applied(None):  # the calibrated values, not another request's
        base_cuts = scan.candidates_from_timeline(timeline) if timeline is not None else []
        values = levels.resolve(choice)
    with levels.applied(choice):
        if interval:
            scenes, times, _ = detect.plan_captures([], duration, interval)
        elif timeline is None:
            return {"available": False, "values": values}
        else:
            scenes, times, _ = detect.plan_captures(scan.candidates_from_timeline(timeline), duration,
                                                    density_cuts=base_cuts)
    return {
        "available": True,
        "estimate": len(scenes),
        "values": values,
        "times": [round(t, 2) for t in times[:MAX_TIMES]],
    }
