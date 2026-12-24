"""Background analysis jobs.

A job is a small state machine: queued -> running -> done | failed. Work runs
on a bounded thread pool so a slow repository never holds an HTTP request
open, and the queue is capped so load is shed instead of piling up.

CODEMAP_WORKERS  concurrent analyses (default 2)
CODEMAP_QUEUE    max queued + running jobs before submit is refused (default 10)
"""

from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import RLock
from typing import Literal
from uuid import uuid4

log = logging.getLogger("codemap.jobs")

Status = Literal["queued", "running", "done", "failed"]


class JobError(Exception):
    """A user-facing failure; carries the HTTP status the sync path would use."""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.status = status


class QueueFull(Exception):
    pass


@dataclass
class Job:
    id: str = field(default_factory=lambda: uuid4().hex)
    status: Status = "queued"
    analysis_id: str | None = None
    error: str | None = None
    status_code: int | None = None
    created: float = field(default_factory=time.time)

    def view(self) -> dict:
        return {
            "job_id": self.id,
            "status": self.status,
            "analysis_id": self.analysis_id,
            "error": self.error,
            "status_code": self.status_code,
        }


class JobRunner:
    def __init__(self, workers: int | None = None, max_pending: int | None = None):
        self._pool = ThreadPoolExecutor(
            max_workers=workers or int(os.environ.get("CODEMAP_WORKERS", "2")),
            thread_name_prefix="analysis",
        )
        self._max_pending = max_pending or int(os.environ.get("CODEMAP_QUEUE", "10"))
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._lock = RLock()

    def submit(self, work: Callable[[], str]) -> Job:
        """Queue `work` (returns an analysis id). Raises QueueFull when saturated."""
        job = Job()
        with self._lock:
            if self.pending() >= self._max_pending:
                raise QueueFull
            self._jobs[job.id] = job
            while len(self._jobs) > 200:
                self._jobs.popitem(last=False)
        self._pool.submit(self._run, job, work)
        return job

    def _run(self, job: Job, work: Callable[[], str]) -> None:
        job.status = "running"
        try:
            job.analysis_id = work()
            job.status = "done"
        except JobError as exc:
            job.error, job.status_code, job.status = str(exc), exc.status, "failed"
        except Exception:
            log.exception("analysis job crashed", extra={"job_id": job.id})
            job.error, job.status_code, job.status = "Analysis failed.", 500, "failed"

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def pending(self) -> int:
        with self._lock:
            return sum(j.status in ("queued", "running") for j in self._jobs.values())
