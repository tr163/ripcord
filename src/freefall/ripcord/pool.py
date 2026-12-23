"""Priority-aware request pool for concurrent model calls."""

from __future__ import annotations

import asyncio
import heapq
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Sequence

PRIORITY_USER = 0
PRIORITY_OBSERVER = 1
PRIORITY_HEDGE = 2


class BudgetExceeded(RuntimeError):
    """The pool's per-minute start budget is exhausted."""


class RequestPool:
    """Limit in-flight work and order waiters by priority (lower = sooner).

    A released slot is handed directly to the highest-priority waiter, so the
    in-flight count stays at max_inflight while waiters exist. `max_starts_per_min`
    optionally caps how many calls begin in any rolling 60 s window.
    """

    def __init__(self, max_inflight: int = 4, max_starts_per_min: int | None = None, clock=time.monotonic) -> None:
        self.max_inflight = max(1, int(max_inflight))
        self.max_starts_per_min = max_starts_per_min
        self._clock = clock
        self._inflight = 0
        self._starts: list[float] = []
        self._waiters: list[tuple[int, int, asyncio.Future]] = []
        self._seq = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    @property
    def waiting(self) -> int:
        return sum(1 for _, _, fut in self._waiters if not fut.done())

    def _prune(self, now: float) -> None:
        cutoff = now - 60.0
        if self._starts and self._starts[0] <= cutoff:
            self._starts = [t for t in self._starts if t > cutoff]

    def _check_budget(self, now: float) -> None:
        if self.max_starts_per_min is None:
            return
        self._prune(now)
        if len(self._starts) >= self.max_starts_per_min:
            raise BudgetExceeded(f"request pool budget exhausted: {self.max_starts_per_min} starts per minute")

    async def acquire(self, priority: int = 1) -> None:
        now = self._clock()
        self._check_budget(now)
        if self._inflight < self.max_inflight and not self._waiters:
            self._inflight += 1
            self._starts.append(now)
            return
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (int(priority), self._seq, fut))
        try:
            await fut
        except asyncio.CancelledError:
            # The slot may have been handed to us just before cancellation.
            if fut.done() and not fut.cancelled():
                self.release()
            raise

    def release(self) -> None:
        while self._waiters:
            _, _, fut = heapq.heappop(self._waiters)
            if fut.done():
                continue
            self._starts.append(self._clock())
            fut.set_result(None)
            return
        if self._inflight > 0:
            self._inflight -= 1

    @asynccontextmanager
    async def slot(self, priority: int = 1):
        await self.acquire(priority)
        try:
            yield
        finally:
            self.release()


class PooledProvider:
    """Provider wrapper that holds one request-pool slot for each stream call."""

    def __init__(self, provider, pool: RequestPool, priority: int = PRIORITY_USER) -> None:
        self.provider = provider
        self.pool = pool
        self.priority = int(priority)
        self.name = getattr(provider, "name", type(provider).__name__)
        self.supports_images = getattr(provider, "supports_images", False)
        self.supports_audio_in = getattr(provider, "supports_audio_in", False)
        self.coordinate_space = getattr(provider, "coordinate_space", None)

    @property
    def timing(self):
        return getattr(self.provider, "timing", None)

    def __getattr__(self, name):
        # Warm-up/usage or vendor attributes live on the wrapped provider.
        return getattr(self.provider, name)

    async def stream(
        self,
        messages,
        *,
        images: Sequence[Any] = (),
        tools: Sequence[Any] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[Any]:
        async with self.pool.slot(self.priority):
            async for chunk in self.provider.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield chunk
