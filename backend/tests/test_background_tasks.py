"""A shutdown waits for journal entries still being written, up to a limit."""

import asyncio
import logging

from app import main
from app.core import background_tasks


def test_the_shutdown_hook_lets_running_work_finish():
    finished = []

    async def work():
        await asyncio.sleep(0.3)
        finished.append(True)

    async def scenario():
        background_tasks.start_background_task(work(), name="doc-synthesis-1")
        await asyncio.sleep(0)
        await main.stop_periodic_tasks()
        assert finished == [True]
        assert background_tasks._tasks == set()

    asyncio.run(scenario())


def test_work_that_outlasts_the_limit_is_reported(caplog):
    async def scenario():
        background_tasks.start_background_task(asyncio.sleep(30), name="doc-synthesis-7")
        return await background_tasks.drain_background_tasks(timeout=0.1)

    with caplog.at_level(logging.INFO):
        assert asyncio.run(scenario()) == 1
    assert "doc-synthesis-7" in caplog.text


def test_failed_work_does_not_stop_the_shutdown():
    async def fail():
        raise RuntimeError("synthetic")

    async def scenario():
        background_tasks.start_background_task(fail(), name="doc-synthesis-8")
        return await background_tasks.drain_background_tasks(timeout=1)

    assert asyncio.run(scenario()) == 0


def test_nothing_running_returns_at_once():
    assert asyncio.run(background_tasks.drain_background_tasks()) == 0
