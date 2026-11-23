"""The request types this app's own routes share: which job, slide, combined
deck or upload a path names. Each is a PATH field of the route's request,
which @route (app/apidocs/route.py) checks against the path.

Routes whose JSON body their handler reads itself say raw_body=RAW: the body
is documented as an object, not parsed by @route, and the handler checks its
own csrf token, as these handlers always have."""
from __future__ import annotations

from typing import Annotated, Any

from msgspec import Meta

from app.apidocs import PATH
from app.apidocs import Request as RequestType

TAG = "Videos"
RAW = dict[str, Any]
PAGE_ONLY = "Used by the page; an agent works through the tools for listing, queueing and converting videos."


class JobPath(RequestType):
    job_id: Annotated[int, PATH, Meta(ge=1, description="The job's id, from list_jobs.", extra={"error": "no such job"})]


class SlidePath(JobPath):
    n: Annotated[int, PATH, Meta(ge=0, description="The slide's number, from get_job.", extra={"error": "no such slide"})]


class CombinedPath(RequestType):
    combined_id: Annotated[int, PATH, Meta(ge=1, description="The combined deck's id.", extra={"error": "no such combined deck"})]


class UploadPath(RequestType):
    upload_id: Annotated[str, PATH, Meta(min_length=1, max_length=128, description="The upload's id, from POST /api/uploads.", extra={"error": "no such upload"})]
