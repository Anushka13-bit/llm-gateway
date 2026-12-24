import asyncio
import logging
from collections.abc import Coroutine

log = logging.getLogger("gateway")


class Background:
    """Work that must not delay a response: log rows, spans, settlements."""

    def __init__(self):
        self.tasks: set[asyncio.Task] = set()

    def spawn(self, work: Coroutine) -> None:
        # The set keeps a reference, otherwise a running task can be garbage collected.
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("background work failed", exc_info=task.exception())

    async def drain(self, seconds: float = 10) -> None:
        if self.tasks:
            _, unfinished = await asyncio.wait(self.tasks, timeout=seconds)
            if unfinished:
                log.error("%d background tasks did not finish before shutdown", len(unfinished))
