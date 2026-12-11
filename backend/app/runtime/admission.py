"""Shared in-process admission control.

Slots are keyed per principal (organization + subject) and also bounded globally. The
per-principal semaphore is acquired before the global one so that one busy principal
cannot occupy a global slot while waiting for its own limit.

Per-principal entries are reference-counted: a principal that has no active or waiting
slots is removed, so a long-lived process does not accumulate one semaphore per key ever
seen. The counter and map are guarded by one lock to keep eviction race-free.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class Admission:
    def __init__(self, global_limit: int, principal_limit: int):
        self._global = asyncio.Semaphore(global_limit)
        self._principal_limit = principal_limit
        self._principals: dict[str, asyncio.Semaphore] = {}
        self._active: dict[str, int] = {}
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def slot(self, key: str) -> AsyncIterator[None]:
        # Counting before acquiring keeps the entry alive while this caller waits, so it
        # can never be evicted out from under a waiter.
        async with self._lock:
            principal = self._principals.get(key)
            if principal is None:
                principal = asyncio.Semaphore(self._principal_limit)
                self._principals[key] = principal
            self._active[key] = self._active.get(key, 0) + 1
        try:
            await principal.acquire()
            try:
                await self._global.acquire()
                try:
                    yield
                finally:
                    self._global.release()
            finally:
                principal.release()
        finally:
            async with self._lock:
                remaining = self._active.get(key, 0) - 1
                if remaining > 0:
                    self._active[key] = remaining
                else:
                    self._active.pop(key, None)
                    self._principals.pop(key, None)
