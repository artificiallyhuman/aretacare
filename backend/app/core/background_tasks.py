"""Work that outlives the request that started it, and that a shutdown waits for.

For short jobs whose result would otherwise just go missing: the journal entries written
after a document upload or a chat reply. Audio transcriptions and Talk saves are not
started here; they keep their state in the database and recover on their own
(`services/audio_transcription_service.py`, `services/talk_session_service.py`).

asyncio tasks, not Starlette's BackgroundTasks: the `get_db` teardown runs after background
tasks, so one of those would pin the request's pooled connection for as long as it ran.
"""

import asyncio
import logging

logger = logging.getLogger(__name__)

# How long a shutdown waits for these. Together with uvicorn's own wait for open requests
# (--timeout-graceful-shutdown 20) and the transcription and Talk hooks (5 s each), it must
# stay under `maxShutdownDelaySeconds` in render.yaml, after which the process is killed.
DRAIN_TIMEOUT_SECONDS = 75

# Strong references: the event loop keeps only weak ones, so a bare create_task can be
# garbage-collected mid-run.
_tasks: set = set()


def start_background_task(coroutine, name: str) -> asyncio.Task:
    task = asyncio.create_task(coroutine, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def drain_background_tasks(timeout: float = DRAIN_TIMEOUT_SECONDS) -> int:
    """Shutdown hook: let running tasks finish. Returns how many were still running when
    the time was up."""
    tasks = set(_tasks)
    if not tasks:
        return 0
    logger.info(f"Shutdown: waiting for {len(tasks)} background task(s)")
    _done, unfinished = await asyncio.wait(tasks, timeout=timeout)
    if unfinished:
        names = ", ".join(sorted(task.get_name() for task in unfinished))
        logger.error(f"Shutdown: {len(unfinished)} background task(s) cut off after {timeout:.0f} s: {names}")
    return len(unfinished)
