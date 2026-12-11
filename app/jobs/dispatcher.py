"""Starts worker processes for queued jobs, at most jobs.max_concurrent at a
time, and kills them on cancel.

YouTube videos are downloaded ahead by a separate download-only worker
(`worker <id> fetch`), one at a time, up to jobs.downloads_ahead fetched or
waiting, so a processing slot that frees up starts on a video that is
already on disk instead of waiting for the network. Processing slots then
take only videos whose file is there. downloads_ahead 0 turns this off: each
worker downloads its own video, as before.

Runs as one asyncio task inside the server (started in app/main.py's
lifespan). It wakes when poked -- a job was queued or cancelled -- and every
few seconds regardless, so a job queued by another process (a `manage`
command) is still picked up.

Each worker gets its own session (process group), so killing one takes its
ffmpeg and yt-dlp children with it.

One dispatcher serves every instance (app/core/instances.py). Each tick it
visits the active instances in turn, borrowing each one's database, and the
limits above are the whole server's: the machine has one set of cores and
one connection. It takes one job at a time from each instance in a rotating
order, so a long queue in one instance cannot starve the others. A worker is
told which instance its job is in (`worker <iid> <job_id>`), and opens only
that instance's database and files; running workers are keyed by
(instance, job id), since job ids are counted per instance.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from typing import Callable, TypeVar

from starlette.concurrency import run_in_threadpool

from app.core import instances
from app.core.config import Config
from app.core.db import Store
from app.models import combined, jobs

POLL_SECONDS = 3.0
KILL_GRACE_SECONDS = 5.0
# Downloads at once. YouTube downloads are bound by the connection, so a
# second one at the same time mostly halves the speed of both.
FETCHES_AT_ONCE = 1

T = TypeVar("T")

# A running worker: the instance its job is in, and the job's id there.
Key = tuple[str, int]


class Dispatcher:
    def __init__(self, manager: instances.Manager, cfg: Config) -> None:
        self.manager = manager
        self.cfg = cfg
        self.processes: dict[Key, asyncio.subprocess.Process] = {}
        self.fetchers: dict[Key, asyncio.subprocess.Process] = {}
        self._wake = asyncio.Event()
        self._watchers: set[asyncio.Task] = set()
        self._stopping = False
        # Where the next round of claims starts, so every instance gets its
        # turn at the front.
        self._turn = 0

    def poke(self) -> None:
        self._wake.set()

    def _in(self, iid: str, work: Callable[[Store], T]) -> T:
        """work with one instance's database, borrowed for the call. Runs in
        a worker thread."""
        with self.manager.borrow(iid) as store:
            return work(store)

    async def _each(self, work: Callable[[Store], T]) -> dict[str, T]:
        """work in every active instance, each with its own database. One
        that is archived or being restored meanwhile is skipped, and one that
        fails is reported; neither stops the rest."""
        results: dict[str, T] = {}
        for instance in self.manager.active():
            try:
                results[instance.iid] = await run_in_threadpool(self._in, instance.iid, work)
            except instances.InstanceError:
                continue
            except Exception as error:  # noqa: BLE001 -- one instance must not stop the others
                print(f"[jobs] instance {instance.iid}: {error!r}", flush=True)
        return results

    async def run(self) -> None:
        requeued = sum((await self._each(jobs.requeue_interrupted)).values())
        if requeued:
            print(f"[jobs] requeued {requeued} job(s) interrupted by the last shutdown", flush=True)
        await self._each(combined.fail_interrupted)
        while True:
            try:
                await self._start_queued()
                await self._start_fetches()
            except Exception as error:  # noqa: BLE001 -- the dispatcher must outlive any one failure
                print(f"[jobs] dispatch failed: {error!r}", flush=True)
            try:
                await asyncio.wait_for(self._wake.wait(), POLL_SECONDS)
            except TimeoutError:
                pass
            self._wake.clear()

    def _rotation(self) -> list[str]:
        """The active instances, starting from a different one each round."""
        iids = [instance.iid for instance in self.manager.active()]
        if not iids:
            return []
        self._turn = (self._turn + 1) % len(iids)
        return iids[self._turn:] + iids[:self._turn]

    async def _claim(self, free: int, claim: Callable[[Store], list[jobs.Job]], fetching: bool) -> None:
        """Up to free jobs, one per instance per pass, until every instance
        is out of work or the slots are full."""
        waiting = self._rotation()
        while free > 0 and waiting:
            for iid in list(waiting):
                if free <= 0:
                    break
                try:
                    claimed = await run_in_threadpool(self._in, iid, claim)
                except instances.InstanceError:
                    claimed = []
                except Exception as error:  # noqa: BLE001 -- one instance must not stop the others
                    print(f"[jobs] instance {iid}: claim failed: {error!r}", flush=True)
                    claimed = []
                if not claimed:
                    waiting.remove(iid)
                    continue
                for job in claimed:
                    await self._spawn(iid, job, fetching)
                    free -= 1

    async def _start_queued(self) -> None:
        free = self.cfg.jobs_max_concurrent - len(self.processes)
        if free <= 0:
            return
        ahead = self.cfg.jobs_downloads_ahead > 0
        await self._claim(free, lambda store: jobs.claim_queued(store, 1, ahead), fetching=False)

    async def _start_fetches(self) -> None:
        if self.cfg.jobs_downloads_ahead <= 0:
            return
        free = FETCHES_AT_ONCE - len(self.fetchers)
        if free <= 0:
            return
        backlog = sum((await self._each(jobs.download_backlog)).values())
        room = self.cfg.jobs_downloads_ahead - backlog
        if room <= 0:
            return
        await self._claim(min(free, room), lambda store: jobs.claim_for_download(store, 1), fetching=True)

    async def _spawn(self, iid: str, job: jobs.Job, fetching: bool) -> None:
        arguments = [sys.executable, "-m", "app", "worker", iid, str(job.id)] + (["fetch"] if fetching else [])
        process = await asyncio.create_subprocess_exec(*arguments, stdin=subprocess.DEVNULL, start_new_session=True)
        key = (iid, job.id)
        (self.fetchers if fetching else self.processes)[key] = process
        what = "downloading ahead" if fetching else "started"
        print(f"[jobs] job {iid}/{job.id} {what} (pid {process.pid}): {job.title}", flush=True)
        watcher = asyncio.create_task(self._watch(key, process, fetching))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)

    async def _watch(self, key: Key, process: asyncio.subprocess.Process, fetching: bool) -> None:
        code = await process.wait()
        (self.fetchers if fetching else self.processes).pop(key, None)
        if self._stopping:
            # Killed by our own shutdown: leave the job running in the
            # record, so the next start requeues it instead of failing it.
            return
        # A worker that exits without finishing or failing its job died
        # (killed, out of memory, a crash below Python). fail_job only touches
        # a job that is still active, so a finished or cancelled one is left
        # as it is; fail_fetch only one still fetching, since a finished
        # download has put its job back in the queue.
        iid, job_id = key
        reason = "the worker stopped unexpectedly" + (f" (exit code {code})" if code else "")
        fail = jobs.fail_fetch if fetching else jobs.fail_job
        try:
            await run_in_threadpool(self._in, iid, lambda store: fail(store, job_id, reason))
        except instances.InstanceError:
            # Archived or being restored: its next start requeues the job.
            pass
        self.poke()

    def _signal(self, process: asyncio.subprocess.Process, sig: int) -> None:
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    async def cancel(self, iid: str, job_id: int) -> None:
        """Kill a running job's worker (the record is already cancelled). iid
        is the instance the job is in: the request's own (Store.scope)."""
        key = (iid, job_id)
        process = self.processes.get(key) or self.fetchers.get(key)
        if process is None or process.returncode is not None:
            self.poke()
            return
        self._signal(process, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), KILL_GRACE_SECONDS)
        except TimeoutError:
            self._signal(process, signal.SIGKILL)

    async def shutdown(self) -> None:
        """Stop every worker. Their jobs are requeued on the next start."""
        self._stopping = True
        everything = list(self.processes.values()) + list(self.fetchers.values())
        for process in everything:
            self._signal(process, signal.SIGTERM)
        for process in everything:
            try:
                await asyncio.wait_for(process.wait(), KILL_GRACE_SECONDS)
            except TimeoutError:
                self._signal(process, signal.SIGKILL)
