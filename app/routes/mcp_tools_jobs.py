"""The tools for the app itself: an agent can queue videos, follow them, choose
slides and start a conversion, on the API key's own account -- the same jobs
the person sees on the page.

Each tool calls the helper its HTTP route calls, so the rules match. What is
missing on purpose: deleting a job or a batch (no tool deletes anything), and
linking Google (a person's decision, session only). The deck files themselves
are fetched over HTTP with the same key, from the download paths a job lists.
"""
from __future__ import annotations

from typing import Any

from anyio import from_thread
from starlette.concurrency import run_in_threadpool

from app.jobs import exports as export_jobs
from app.mcp.registry import Call, Refusal, Registry, Tool
from app.models import jobs
from app.routes.exports import start_checked
from app.routes.helpers import get_dispatcher, spawn
from app.routes.jobs import retry_checked
from app.routes.youtube import queue_url
from app.sources import youtube

JOB_ID_SCHEMA = {"type": "integer", "minimum": 1, "description": "The job's id, from list_jobs."}


def _schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _own_job(call: Call, job_id: int) -> jobs.Job:
    """The caller's job. Someone else's answers like a missing one, as
    routes.helpers.owned_job does."""
    job = jobs.get_job(call.store, job_id)
    if job is None or job.deleted or job.user_id != call.actor.user.id:
        raise Refusal("no such job")
    return job


def list_jobs(call: Call) -> dict[str, Any]:
    call.bind({})
    return {"jobs": [job.to_public() for job in jobs.list_user_jobs(call.store, call.actor.user.id)]}


def get_job(call: Call) -> dict[str, Any]:
    args = call.bind({"job_id": int})
    return _own_job(call, args["job_id"]).to_public(with_slides=True)


def add_youtube(call: Call) -> dict[str, Any]:
    args = call.bind({"url": str})
    if not call.config.youtube_enabled:
        raise Refusal("YouTube import is switched off")
    try:
        created = queue_url(call.store, call.config, call.actor.user.id, args["url"])
    except youtube.YouTubeError as failure:
        raise Refusal(str(failure)) from None
    return {"batch": created[0].batch if created else None, "jobs": [job.to_public() for job in created]}


def cancel_job(call: Call) -> dict[str, Any]:
    args = call.bind({"job_id": int})
    job = _own_job(call, args["job_id"])
    cancelled = jobs.cancel_job(call.store, job.id)
    if cancelled is None:
        raise Refusal("the job is not running")
    # Tools run in a worker thread; the dispatcher lives on the event loop.
    from_thread.run(get_dispatcher(call.request).cancel, job.id)
    return cancelled.to_public()


def retry_job(call: Call) -> dict[str, Any]:
    args = call.bind({"job_id": int})
    retried = retry_checked(call.store, _own_job(call, args["job_id"]))
    if isinstance(retried, str):
        raise Refusal(retried)
    # The dispatcher finds it on its next pass, within a few seconds.
    return retried.to_public()


def set_slides_excluded(call: Call) -> dict[str, Any]:
    args = call.bind({"job_id": int, "slides": list, "excluded": bool})
    numbers = args["slides"]
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in numbers):
        raise Refusal("slides must be a list of slide numbers")
    job = _own_job(call, args["job_id"])
    updated = jobs.set_slides_excluded(call.store, job.id, numbers, args["excluded"])
    if updated is None:
        raise Refusal("no such slide")
    return {"ok": True, "included_count": len(updated.included_slides)}


def export_job(call: Call) -> dict[str, Any]:
    args = call.bind({"job_id": int, "kinds": list})
    kinds = args["kinds"]
    if not kinds or any(kind not in jobs.EXPORT_KINDS for kind in kinds):
        raise Refusal(f"kinds must be some of {', '.join(jobs.EXPORT_KINDS)}")
    job = _own_job(call, args["job_id"])
    started = start_checked(call.store, call.config, job, kinds)
    if isinstance(started, str):
        raise Refusal(started)

    def begin() -> None:
        spawn(call.request, run_in_threadpool(export_jobs.run_export, call.store, call.config, job.id, kinds, False))

    from_thread.run_sync(begin)
    return started.to_public()


def register(registry: Registry) -> None:
    registry.register(Tool(
        name="list_jobs",
        title="List videos",
        description="Every video on this account, newest first: status, progress, title, batch and slide counts.",
        call=list_jobs,
        read_only=True,
    ))
    registry.register(Tool(
        name="get_job",
        title="Get a video",
        description="One video in full, including every slide: number, timestamps, and whether it is left out of the deck.",
        call=get_job,
        input_schema=_schema({"job_id": JOB_ID_SCHEMA}),
        read_only=True,
    ))
    registry.register(Tool(
        name="add_youtube",
        title="Add a YouTube video or playlist",
        description="Queue a YouTube video, playlist or channel tab for slide extraction: one job per video. It runs in the background; follow it with list_jobs.",
        call=add_youtube,
        input_schema=_schema({"url": {"type": "string", "description": "The YouTube address."}}),
    ))
    registry.register(Tool(
        name="cancel_job",
        title="Cancel a video",
        description="Stop a video that is queued or being processed. It stays in the list as cancelled and can be run again with retry_job.",
        call=cancel_job,
        input_schema=_schema({"job_id": JOB_ID_SCHEMA}),
    ))
    registry.register(Tool(
        name="retry_job",
        title="Run a video again",
        description="Queue a finished, failed or cancelled video again. A finished one's slides are replaced, including any choices made about them.",
        call=retry_job,
        input_schema=_schema({"job_id": JOB_ID_SCHEMA}),
        destructive=True,
    ))
    registry.register(Tool(
        name="set_slides_excluded",
        title="Leave slides out, or put them back",
        description="Choose which slides go in the deck. excluded: true leaves the numbered slides out, false puts them back. Slide numbers come from get_job.",
        call=set_slides_excluded,
        input_schema=_schema({
            "job_id": JOB_ID_SCHEMA,
            "slides": {"type": "array", "items": {"type": "integer"}, "description": "Slide numbers."},
            "excluded": {"type": "boolean"},
        }),
    ))
    registry.register(Tool(
        name="export_job",
        title="Convert a video to a deck",
        description="Start making decks from a finished video's included slides. kinds is any of pptx, pdf, gslides (gslides needs a Google account linked on the page). It runs in the background; get_job reports each one's status.",
        call=export_job,
        input_schema=_schema({
            "job_id": JOB_ID_SCHEMA,
            "kinds": {"type": "array", "items": {"type": "string", "enum": ["pptx", "pdf", "gslides"]}},
        }),
    ))
