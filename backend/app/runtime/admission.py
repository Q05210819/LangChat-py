"""Shared in-process admission control.

Slots are keyed per principal (organization + subject) and also bounded globally. The
per-principal semaphore is acquired before the global one so that one busy principal
cannot occupy a global slot while waiting for its own limit.
"""

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class Admission:
    def __init__(self, global_limit: int, principal_limit: int):
        self._global = asyncio.Semaphore(global_limit)
        self._principals: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(principal_limit),
        )

    @asynccontextmanager
    async def slot(self, key: str) -> AsyncIterator[None]:
        principal = self._principals[key]
        await principal.acquire()
        try:
            await self._global.acquire()
            try:
                yield
            finally:
                self._global.release()
        finally:
            principal.release()
