"""
Dashboard chat turns that finish without the page. (2026-12-03: on the phone, the screen turning off
dropped the streaming connection, the answer was cancelled with it and the page showed an error;
Telegram, by contrast, always delivers.)

- start(): the turn runs as a background task (core/chat.stream_reply) that doesn't depend on any
  connection; its events are stored on the job, numbered.
- follow(): yields a job's events from a given number on, waiting for new ones until the turn ends -
  the first stream right after start(), and every later one when the page comes back (screen on,
  network back, a reload: the page keeps the job id until the answer is in).
- A finished job is also written to state/chat_jobs/<id>.json, so its answer survives a restart of
  the dashboard; jobs older than KEEP_HOURS are dropped.
- cancel(): the Stop button. A turn still running after MAX_MINUTES is stopped the same way.

The dashboard runs as one process (app.py), so the running jobs live in memory.
"""
import asyncio
import json
import logging
import os
import secrets
import time

from core.chat import stream_reply

logger = logging.getLogger("AI_COACH_V1.chat_jobs")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state", "chat_jobs")
KEEP_HOURS = 48
MAX_MINUTES = 15   # a turn still running after this long is stopped (2026-12-19, self-heal)


class Job:
    def __init__(self, job_id: str, message: str):
        self.id, self.message, self.created = job_id, message, time.time()
        self.events: list[dict] = []
        self.done = False
        self.task: asyncio.Task | None = None
        self.changed = asyncio.Event()

    def add(self, event: dict):
        self.events.append({**event, "job": self.id, "i": len(self.events)})
        self.changed.set()


JOBS: dict[str, Job] = {}


def _path(job_id: str) -> str:
    return os.path.join(STATE_DIR, f"{job_id}.json")


def _save(job: Job):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(_path(job.id) + ".tmp", "w") as f:
            json.dump({"id": job.id, "message": job.message, "created": job.created, "events": job.events}, f)
        os.replace(_path(job.id) + ".tmp", _path(job.id))
    except OSError as e:
        logger.warning(f"Chat job {job.id} not saved: {e}")


def _prune():
    cutoff = time.time() - KEEP_HOURS * 3600
    for job_id in [j for j, job in JOBS.items() if job.done and job.created < cutoff]:
        JOBS.pop(job_id, None)
    try:
        for name in os.listdir(STATE_DIR):
            path = os.path.join(STATE_DIR, name)
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
    except OSError:
        pass


def get(job_id: str) -> Job | None:
    """A job from memory, or a finished one from its file (after a restart), or None."""
    if job_id in JOBS:
        return JOBS[job_id]
    if not job_id.isalnum():
        return None
    try:
        with open(_path(job_id)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    job = Job(data["id"], data.get("message", ""))
    job.created, job.events, job.done = data.get("created", 0), data.get("events", []), True
    return job


async def _run(job: Job, history, agent, local_only, use_claude):
    try:
        async with asyncio.timeout(MAX_MINUTES * 60):   # a hung model call doesn't spin forever
            async for event in stream_reply(job.message, history, agent, local_only, use_claude):
                job.add(event)
    except TimeoutError:
        logger.error(f"Chat job {job.id} stopped after {MAX_MINUTES} min.")
        job.add({"type": "final", "agent": "error",
                 "content": f"No answer after {MAX_MINUTES} minutes - stopped. Please ask again."})
        job.add({"type": "end"})
    except asyncio.CancelledError:
        job.add({"type": "final", "agent": "error", "content": "Stopped."})
        job.add({"type": "end"})
    except Exception as e:   # stream_reply reports its own errors; this is a last resort
        logger.error(f"Chat job {job.id} failed", exc_info=True)
        job.add({"type": "final", "agent": "error", "content": f"An error occurred: {e}"})
        job.add({"type": "end"})
    finally:
        if not job.events or job.events[-1].get("type") != "end":
            job.add({"type": "end"})
        job.done = True
        job.changed.set()
        _save(job)
        final = next((e for e in reversed(job.events) if e.get("type") == "final"), None)
        if final and final.get("agent") != "error":   # kept for good (core/chat_log.py)
            from core import chat_log
            await asyncio.to_thread(chat_log.record, "dashboard", job.message, final.get("content") or "",
                                    final.get("agent"), final.get("model"))
        logger.info(f"Chat job {job.id} finished ({len(job.events)} events).")


def start(message: str, history: list[dict] | None, agent: str | None, local_only: bool, use_claude: bool,
          job_id: str | None = None) -> Job:
    """Starts the turn (once: the same `job_id` again - a resent request - follows the running one).
    `job_id` comes from the page, so it can pick the answer up even if no event ever reached it."""
    _prune()
    if job_id and (existing := get(job_id)):
        return existing
    if not (job_id and job_id.isalnum() and len(job_id) <= 40):
        job_id = secrets.token_hex(12)
    job = Job(job_id, message)
    JOBS[job.id] = job
    job.task = asyncio.create_task(_run(job, history, agent, local_only, use_claude))
    return job


async def follow(job: Job, after: int = 0):
    """The job's events numbered `after` and up, as they come, until the end."""
    i = after
    while True:
        while i < len(job.events):
            yield job.events[i]
            i += 1
        if job.done:
            return
        job.changed.clear()
        if i < len(job.events):   # an event came in between
            continue
        await job.changed.wait()


def cancel(job_id: str) -> bool:
    job = JOBS.get(job_id)
    if job and job.task and not job.done:
        job.task.cancel()
        return True
    return False
