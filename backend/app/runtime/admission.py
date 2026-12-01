"""Shared in-process admission control.

Slots are keyed per principal (organization + subject) and also bounded globally. The
per-principal semaphore is acquired before the global one so that one busy principal
cannot occupy a global slot while waiting for its own limit.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class Admission:
    def __init__(self, global_limit: int, principal_limit: int):
        self._global = asyncio.Semaphore(global_limit)
        self._principal_limit = principal_limit
        self._principals: dict[str, asyncio.Semaphore] = {}
        self._lock = asyncio.Lock()

    async def _principal(self, key: str) -> asyncio.Semaphore:
        async with self._lock:
            semaphore = self._principals.get(key)
            if semaphore is None:
                semaphore = asyncio.Semaphore(self._principal_limit)
                self._principals[key] = semaphore
            return semaphore

    @asynccontextmanager
    async def slot(self, key: str) -> AsyncIterator[None]:
        principal = await self._principal(key)
        await principal.acquire()
        try:
            await self._global.acquire()
            try:
                yield
            finally:
                self._global.release()
        finally:
            principal.release()
