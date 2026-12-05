"""Distributed admission leases shared by every app instance (SaaS Wave 3-D).

The in-process :class:`app.runtime.admission.Admission` semaphores only bound a single
process. Behind a load balancer a tenant could therefore run ``N × workers`` concurrent
runs. This module adds a lease store so the bound is enforced across instances:

* ``org:{organization_id}:runs`` — concurrent runs for one organization.
* ``org:{organization_id}:principal:{subject_id}`` — concurrent runs for one principal.

A lease is a member of a Redis sorted set scored by its expiry. ``acquire`` first removes
expired members, then admits only while the cardinality is below the limit; ``renew``
refreshes the member's score (the heartbeat runs every ``ttl / 3``); ``release`` removes
it. A crashed instance therefore frees its slots after at most one TTL, with no reaper.

Both stores follow the :class:`LeaseStore` protocol. ``MemoryLeaseStore`` is the
single-process implementation used by tests and by a deployment without Redis.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Protocol

from app.api.errors import PlatformError

logger = logging.getLogger(__name__)

DEFAULT_LEASE_TTL_SECONDS = 30

_ACQUIRE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local expire_at = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local token = ARGV[4]
local ttl_ms = tonumber(ARGV[5])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) >= limit then
  return 0
end
redis.call('ZADD', key, expire_at, token)
redis.call('PEXPIRE', key, ttl_ms)
return 1
"""

_RENEW_LUA = """
local key = KEYS[1]
local token = ARGV[1]
local expire_at = ARGV[2]
local ttl_ms = tonumber(ARGV[3])
if redis.call('ZSCORE', key, token) then
  redis.call('ZADD', key, expire_at, token)
  redis.call('PEXPIRE', key, ttl_ms)
  return 1
end
return 0
"""


class LeaseStore(Protocol):
    async def acquire(self, key: str, limit: int, ttl_seconds: int, token: str) -> bool: ...

    async def renew(self, key: str, token: str, ttl_seconds: int) -> bool: ...

    async def release(self, key: str, token: str) -> None: ...


def _ms_now() -> int:
    return int(time.time() * 1000)


class RedisLeaseStore:
    """ZSET-backed leases, atomic because purge+count+add run in one Lua script."""

    def __init__(self, redis) -> None:
        self._redis = redis

    async def acquire(self, key: str, limit: int, ttl_seconds: int, token: str) -> bool:
        now = _ms_now()
        granted = await self._redis.eval(
            _ACQUIRE_LUA, 1, key,
            now, now + ttl_seconds * 1000, int(limit), token, ttl_seconds * 1000,
        )
        return bool(granted)

    async def renew(self, key: str, token: str, ttl_seconds: int) -> bool:
        now = _ms_now()
        renewed = await self._redis.eval(
            _RENEW_LUA, 1, key, token, now + ttl_seconds * 1000, ttl_seconds * 1000,
        )
        return bool(renewed)

    async def release(self, key: str, token: str) -> None:
        await self._redis.zrem(key, token)


class MemoryLeaseStore:
    """Process-local leases for tests and Redis-less deployments."""

    def __init__(self) -> None:
        self._leases: dict[str, dict[str, float]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _expiry(ttl_seconds: int) -> float:
        return time.monotonic() + ttl_seconds

    def _purge(self, key: str, now: float) -> dict[str, float]:
        members = self._leases.get(key, {})
        for token, expiry in list(members.items()):
            if expiry <= now:
                members.pop(token, None)
        if not members:
            self._leases.pop(key, None)
        return members

    async def acquire(self, key: str, limit: int, ttl_seconds: int, token: str) -> bool:
        async with self._lock:
            now = time.monotonic()
            members = self._purge(key, now)
            if len(members) >= limit:
                return False
            self._leases.setdefault(key, {})[token] = self._expiry(ttl_seconds)
            return True

    async def renew(self, key: str, token: str, ttl_seconds: int) -> bool:
        async with self._lock:
            now = time.monotonic()
            members = self._purge(key, now)
            if token not in members:
                return False
            members[token] = self._expiry(ttl_seconds)
            return True

    async def release(self, key: str, token: str) -> None:
        async with self._lock:
            members = self._leases.get(key)
            if members is None:
                return
            members.pop(token, None)
            if not members:
                self._leases.pop(key, None)


class DistributedAdmission:
    """Cross-instance admission control over a :class:`LeaseStore`.

    Acquisition order mirrors the in-process class: take the principal lease first, then
    the organization lease, so a busy principal cannot hold an organization slot while
    waiting for its own. A store outage fails *open* (with a warning): a broken Redis must
    not stop every run, matching the rate limiter's policy.
    """

    def __init__(
        self, store: LeaseStore, *, lease_ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        fail_open: bool = True,
    ) -> None:
        self._store = store
        self._ttl = lease_ttl_seconds
        self._fail_open = fail_open

    async def _try_acquire(self, key: str, limit: int, token: str) -> bool:
        try:
            return await self._store.acquire(key, limit, self._ttl, token)
        except Exception:  # noqa: BLE001 - availability over strictness here
            logger.warning('lease store unavailable; allowing slot', exc_info=True)
            return self._fail_open

    async def _renew(self, key: str, token: str) -> None:
        try:
            await self._store.renew(key, token, self._ttl)
        except Exception:  # noqa: BLE001 - heartbeat is best effort
            logger.warning('lease renewal failed', exc_info=True)

    async def _release(self, key: str, token: str) -> None:
        try:
            await self._store.release(key, token)
        except Exception:  # noqa: BLE001 - a TTL will clean up
            logger.warning('lease release failed; will expire', exc_info=True)

    @asynccontextmanager
    async def slot(
        self, *, organization_id: str, subject_id: str,
        global_limit: int, principal_limit: int,
    ) -> AsyncIterator[None]:
        global_key = f'org:{organization_id}:runs'
        principal_key = f'org:{organization_id}:principal:{subject_id}'
        token = uuid.uuid4().hex
        held: list[str] = []

        if principal_limit and principal_limit > 0:
            if not await self._try_acquire(principal_key, principal_limit, token):
                raise PlatformError(
                    'RUNADMISSION_EXCEEDED', '同一账号的并发运行数已达上限', 429,
                )
            held.append(principal_key)
        if global_limit and global_limit > 0:
            if not await self._try_acquire(global_key, global_limit, token):
                for key in held:
                    await self._release(key, token)
                raise PlatformError(
                    'RUNADMISSION_EXCEEDED', '该组织的并发运行数已达上限', 429,
                )
            held.append(global_key)

        heartbeat = asyncio.create_task(self._heartbeat(held, token))
        try:
            yield
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
            for key in held:
                await self._release(key, token)

    async def _heartbeat(self, keys: list[str], token: str) -> None:
        interval = max(1, self._ttl // 3)
        while True:
            await asyncio.sleep(interval)
            for key in keys:
                await self._renew(key, token)

    @asynccontextmanager
    async def org_slot(
        self, *, organization_id: str, scope: str, limit: int,
    ) -> AsyncIterator[None]:
        """Hold one organization-scoped lease family, e.g. ``jobs``.

        Jobs do not have a principal dimension, so they use a single key per scope
        instead of the run admission's principal+organization pair.
        """
        if not limit or limit <= 0:
            yield
            return
        key = f'org:{organization_id}:{scope}'
        token = uuid.uuid4().hex
        if not await self._try_acquire(key, limit, token):
            raise PlatformError(
                'JOBADMISSION_EXCEEDED', '该组织的并发任务数已达上限', 429,
            )
        heartbeat = asyncio.create_task(self._heartbeat([key], token))
        try:
            yield
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
            await self._release(key, token)


# --- Process-wide store -------------------------------------------------------

_store: LeaseStore | None = None


def configure_lease_store(store: LeaseStore | None) -> None:
    """Install the process-wide lease store. Called once from the app lifespan."""
    global _store
    _store = store


def reset_lease_store() -> None:
    global _store
    _store = None


def lease_store_configured() -> bool:
    return _store is not None


@asynccontextmanager
async def job_admission_slot(
    *, organization_id: str, limit: int,
) -> AsyncIterator[None]:
    """Hold one of the organization's ``job_concurrency`` slots across instances.

    Without a store the dispatcher falls back to its own process-local counter, so a
    Redis-less deployment still bounds concurrent jobs per organization.
    """
    store = _store
    if store is None or not limit or limit <= 0:
        yield
        return
    async with DistributedAdmission(store).org_slot(
        organization_id=organization_id, scope='jobs', limit=limit,
    ):
        yield


@asynccontextmanager
async def admission_slot(
    *, organization_id: str, subject_id: str, global_limit: int, principal_limit: int,
) -> AsyncIterator[None]:
    """Hold distributed admission when a store is configured; otherwise pass through.

    With no store the runtime keeps using its in-process semaphores, so importing this
    module changes nothing for a single-process deployment or a unit test.
    """
    store = _store
    if store is None:
        yield
        return
    admission = DistributedAdmission(store)
    async with admission.slot(
        organization_id=organization_id,
        subject_id=subject_id,
        global_limit=global_limit,
        principal_limit=principal_limit,
    ):
        yield


__all__ = [
    'DEFAULT_LEASE_TTL_SECONDS',
    'DistributedAdmission',
    'LeaseStore',
    'MemoryLeaseStore',
    'RedisLeaseStore',
    'admission_slot',
    'configure_lease_store',
    'job_admission_slot',
    'lease_store_configured',
    'reset_lease_store',
]
