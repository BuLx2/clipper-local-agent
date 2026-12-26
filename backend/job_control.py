"""
job_control.py
----------------
Thread-safe pause/stop signaling shared across all pipelines
(podcast/movie via pipeline.py, Content Engine via content_pipeline.py).

WHY A SEPARATE MODULE: pipelines run inside worker threads spawned by
asyncio.to_thread (see pipeline.py's module docstring for why). The
FastAPI route handler that receives a "pause" or "stop" request runs on
the asyncio event loop thread, not the worker thread -- so we need a
plain, thread-safe way for one thread to signal another. threading.Event
is exactly that: safe to set() from one thread and wait()/is_set() from
another, no asyncio involved.

STOP IS PERMANENT: once a job is marked stopped, its entry is left in
place (so is_stopped() keeps returning True if checked again) but there
is deliberately no "unstop" function. A stopped job is terminal --
starting it again means creating a brand new job_id, not resuming this
one. This matches the product requirement: "stop means stop and no way
to restart."

PAUSE IS RESUMABLE: a paused job's worker thread blocks inside
wait_if_paused() until either resume() is called (the Event is set,
the wait returns, execution continues) or stop() is called (checked
separately so a paused-then-stopped job doesn't hang forever waiting
for a resume that will never come).

NOTE ON RESTARTS: this state is in-memory only, same as ws_manager's
connection list. If the FastAPI process restarts, all job_control state
is gone -- but so is the worker thread that would have read it, since
threads don't survive a process restart either. The durable record of
"this job was stopped" lives in the jobs/content_jobs table's status
column (see database.py), not here. This module only needs to survive
as long as the thread it's controlling does.
"""

import threading


class _JobControl:
    def __init__(self):
        self._lock = threading.Lock()
        # Each entry: {"paused": bool, "stopped": bool, "resume_event": threading.Event}
        # resume_event starts SET (not paused) -- wait() on an already-set
        # Event returns immediately, so unpaused jobs never block here.
        self._jobs: dict[str, dict] = {}

    def _ensure(self, job_id: str) -> dict:
        with self._lock:
            if job_id not in self._jobs:
                entry = {
                    "paused": False,
                    "stopped": False,
                    "resume_event": threading.Event(),
                }
                entry["resume_event"].set()
                self._jobs[job_id] = entry
            return self._jobs[job_id]

    def pause(self, job_id: str):
        entry = self._ensure(job_id)
        entry["paused"] = True
        entry["resume_event"].clear()

    def resume(self, job_id: str):
        entry = self._ensure(job_id)
        entry["paused"] = False
        entry["resume_event"].set()

    def stop(self, job_id: str):
        entry = self._ensure(job_id)
        entry["stopped"] = True
        # Also release any pause-wait so a paused job doesn't block
        # forever waiting on a resume that will never come -- the
        # worker thread wakes up, checks is_stopped(), and exits.
        entry["resume_event"].set()

    def is_stopped(self, job_id: str) -> bool:
        entry = self._ensure(job_id)
        return entry["stopped"]

    def is_paused(self, job_id: str) -> bool:
        entry = self._ensure(job_id)
        return entry["paused"]

    def wait_if_paused(self, job_id: str):
        """
        Call at every safe checkpoint (stage boundaries, between clips).
        Blocks here if paused; returns immediately if not. Does NOT
        raise on stop -- callers must separately check is_stopped()
        after this returns, since a stop during a pause wakes this up
        without un-pausing in the traditional sense.
        """
        entry = self._ensure(job_id)
        entry["resume_event"].wait()

    def cleanup(self, job_id: str):
        """Call once a job reaches a terminal state (DONE/ERROR/STOPPED)
        to stop accumulating dead entries for jobs that will never be
        controlled again."""
        with self._lock:
            self._jobs.pop(job_id, None)


# Module-level singleton -- same pattern as ws_manager's `manager`,
# imported and shared by pipeline.py, content_pipeline.py, main.py.
job_control = _JobControl()