import asyncio
import time

import pytest

from freefall.config import Config, load_config
from freefall.providers.base import ProviderError
from freefall.ripcord import factory
from freefall.ripcord.hedge import HedgedProvider
from freefall.ripcord.pool import (
    PRIORITY_OBSERVER,
    PRIORITY_USER,
    BudgetExceeded,
    PooledProvider,
    RequestPool,
)


# ------------------------------------------------------------------- RequestPool


def test_pool_limits_inflight_and_wakes_by_priority():
    async def scenario():
        pool = RequestPool(max_inflight=1)
        await pool.acquire(priority=1)
        assert pool.inflight == 1
        order = []
        gates = {name: asyncio.Event() for name in ("low", "mid", "high")}

        async def waiter(name, priority):
            await pool.acquire(priority)
            order.append(name)
            await gates[name].wait()
            pool.release()

        low = asyncio.create_task(waiter("low", 5))
        high = asyncio.create_task(waiter("high", 0))
        mid = asyncio.create_task(waiter("mid", 2))
        await asyncio.sleep(0)
        assert pool.waiting == 3 and pool.inflight == 1
        pool.release()
        await asyncio.sleep(0)
        assert order == ["high"] and pool.inflight == 1
        gates["high"].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert order == ["high", "mid"]
        gates["mid"].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert order == ["high", "mid", "low"]
        gates["low"].set()
        await asyncio.gather(low, mid, high)
        assert pool.inflight == 0 and pool.waiting == 0

    asyncio.run(scenario())


def test_pool_budget_and_clock_roll():
    now = [100.0]
    pool = RequestPool(max_inflight=2, max_starts_per_min=2, clock=lambda: now[0])

    async def scenario():
        async with pool.slot(1):
            pass
        async with pool.slot(1):
            pass
        with pytest.raises(BudgetExceeded):
            await pool.acquire(1)
        now[0] += 61.0  # rolling window expires
        async with pool.slot(1):
            pass

    asyncio.run(scenario())


def test_pool_cancelled_waiter_does_not_leak_slot():
    async def scenario():
        pool = RequestPool(max_inflight=1)
        await pool.acquire(1)
        fut = asyncio.create_task(pool.acquire(1))
        await asyncio.sleep(0)
        fut.cancel()
        with pytest.raises(asyncio.CancelledError):
            await fut
        pool.release()
        assert pool.inflight == 0
        async with pool.slot(1):
            assert pool.inflight == 1
        assert pool.inflight == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------- HedgedProvider


class FakeProvider:
    def __init__(self, chunks=(), *, delay=0.0, error=None, name="fake", space="norm1000"):
        self.chunks = list(chunks)
        self.delay = delay
        self.error = error
        self.name = name
        self.coordinate_space = space
        self.supports_images = True
        self.timing = {"owner": name}
        self.calls = 0
        self.closed = False

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        self.calls += 1
        try:
            for chunk in self.chunks:
                if self.delay:
                    await asyncio.sleep(self.delay)
                yield chunk
            if self.error is not None:
                raise self.error
        finally:
            self.closed = True


def collect(provider, **kw):
    async def go():
        out = []
        async for chunk in provider.stream([], **kw):
            out.append(chunk)
        return out

    return asyncio.run(go())


def test_hedge_first_usable_line_wins_and_losers_are_closed():
    slow = FakeProvider(["click 1 1\n"], delay=0.05, name="slow")
    fast = FakeProvider(["click 2 2\n", "press return\n"], delay=0.005, name="fast")
    h = HedgedProvider([slow, fast])
    assert collect(h) == ["click 2 2\n", "press return\n"]
    assert slow.calls == 1 and fast.calls == 1
    assert slow.closed is True and h.timing == {"owner": "fast"}
    assert h.name.startswith("hedge(") and h.coordinate_space == "norm1000"


def test_hedge_ignores_unaccepted_lines_until_a_real_command_arrives():
    chatty = FakeProvider(["I will think about it\n"], delay=0.005, name="prose")
    cmd = FakeProvider(["click 5 5\n"], delay=0.04, name="cmd")
    h = HedgedProvider([chatty, cmd], accept=lambda line: line.startswith("click "))
    assert collect(h) == ["click 5 5\n"]
    assert chatty.closed is True and h.timing == {"owner": "cmd"}


def test_hedge_final_line_without_newline_still_wins_at_done():
    p = FakeProvider(["press return"], name="tail")
    h = HedgedProvider([p])
    assert collect(h) == ["press return"]


def test_hedge_default_rejects_prose_lines():
    chatty = FakeProvider(["Let me look at the screen\n", "click 9 9\n"], delay=0.05, name="chatty")
    cmd = FakeProvider(["click 5 5\n"], delay=0.01, name="cmd")
    h = HedgedProvider([chatty, cmd])
    assert collect(h) == ["click 5 5\n"]
    assert chatty.closed is True and h.timing == {"owner": "cmd"}


def test_hedge_all_fail_raises_last_error():
    p1 = FakeProvider([], error=RuntimeError("first"), name="a")
    p2 = FakeProvider([], error=ProviderError("second"), name="b")
    with pytest.raises(Exception):
        collect(HedgedProvider([p1, p2]))


def test_hedge_winner_midstream_error_propagates_and_loser_never_runs():
    fast = FakeProvider(["click 1 1\n"], delay=0.005, error=RuntimeError("boom"), name="fast")
    slow = FakeProvider(["click 9 9\n", "press return\n"], delay=0.05, name="slow")
    h = HedgedProvider([slow, fast])
    got = []

    async def go():
        async for chunk in h.stream([]):
            got.append(chunk)

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(go())
    assert got == ["click 1 1\n"]  # slow provider's plan never reached the caller
    time.sleep(0.01)
    assert slow.closed is True


def test_hedge_rejects_mismatched_coordinate_spaces():
    with pytest.raises(ValueError, match="coordinate_space"):
        HedgedProvider([FakeProvider(space="pixels"), FakeProvider(space="norm1000")])


# ------------------------------------------------------------------- factory/config


def test_make_provider_returns_pooled_primary_without_hedge(monkeypatch):
    primary = FakeProvider(name="primary")
    monkeypatch.setattr(factory, "get_provider", lambda spec, cfg: primary)
    cfg = type("Cfg", (), {"provider": "p:1", "hedge": [], "max_inflight": 3})()
    result = factory.make_provider(cfg)
    assert isinstance(result, PooledProvider) and result.provider is primary
    assert result.pool is result.ripcord_pool and result.pool.max_inflight == 3
    assert result.priority == PRIORITY_USER


def test_pool_priority_between_user_observer_and_hedge_under_one_slot():
    async def go():
        pool = RequestPool(max_inflight=1)
        order = []
        gates = {name: asyncio.Event() for name in ("hedge", "observer", "user")}

        async def worker(name, priority):
            async with pool.slot(priority):
                order.append(name)
                await gates[name].wait()

        hedge = asyncio.create_task(worker("hedge", 2))
        await asyncio.sleep(0)
        assert order == ["hedge"] and pool.inflight == 1
        observer = asyncio.create_task(worker("observer", 1))
        user = asyncio.create_task(worker("user", 0))
        await asyncio.sleep(0)
        assert pool.waiting == 2
        gates["hedge"].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert order == ["hedge", "user"]  # user (0) jumps ahead of observer (1)
        gates["user"].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert order == ["hedge", "user", "observer"]
        gates["observer"].set()
        await asyncio.gather(hedge, observer, user)
        assert pool.inflight == 0 and pool.waiting == 0

    asyncio.run(go())


def test_pool_cancelled_hedge_waiter_frees_place_for_observer():
    async def go():
        pool = RequestPool(max_inflight=1)
        await pool.acquire(0)  # user turn running
        hedge_fut = asyncio.create_task(pool.acquire(2))
        await asyncio.sleep(0)
        observer_fut = asyncio.create_task(pool.acquire(1))
        await asyncio.sleep(0)
        assert pool.waiting == 2
        hedge_fut.cancel()  # lost hedge cancelled before it ever started
        await asyncio.sleep(0)
        assert pool.waiting == 1
        pool.release()
        await asyncio.wait_for(observer_fut, 1.0)  # observer gets the freed slot
        assert pool.inflight == 1
        pool.release()
        assert pool.inflight == 0

    asyncio.run(go())


def test_pooled_provider_holds_slot_and_releases_on_aclose():
    async def go():
        pool = RequestPool(max_inflight=1)
        p1 = FakeProvider(["click 1 1\n", "click 2 2\n"], delay=0.02, name="p1")
        p2 = FakeProvider(["click 3 3\n"], name="p2")
        w1 = PooledProvider(p1, pool, PRIORITY_USER)
        w2 = PooledProvider(p2, pool, PRIORITY_OBSERVER)
        gen = w1.stream([])
        assert await gen.__anext__() == "click 1 1\n"
        assert pool.inflight == 1

        async def consume():
            return [c async for c in w2.stream([])]

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.02)
        assert not task.done() and pool.waiting == 1
        await gen.aclose()  # consumer stopped early: slot must be released
        assert await asyncio.wait_for(task, 1.0) == ["click 3 3\n"]
        assert pool.inflight == 0 and pool.waiting == 0

    asyncio.run(go())


def test_make_provider_wraps_with_hedge_and_dedupes(monkeypatch):
    made = []

    def fake_get(spec, cfg):
        p = FakeProvider(name=spec)
        made.append(spec)
        return p

    monkeypatch.setattr(factory, "get_provider", fake_get)
    cfg = type("Cfg", (), {"provider": "p:1", "hedge": ["opencode-go:deepseek-v4.1-flash-fast", "p:1", "q:2", "q:2"]})()
    h = factory.make_provider(cfg)
    assert isinstance(h, HedgedProvider)
    assert made == ["p:1", "opencode-go:deepseek-v4.1-flash-fast", "q:2"]


def test_make_observer_provider_uses_separate_instance_shares_session_and_pool():
    class P:
        def __init__(self, name, session_id):
            self.name = name
            self.session_id = session_id

    made = []

    def fake_get(spec, cfg):
        made.append(spec)
        return P("observer", "fresh")

    base = P("planner", "shared-session")
    pool = RequestPool(max_inflight=3)
    cfg = Config(provider="opencode-go:deepseek-v4.1-flash-fast")
    obs = factory.make_observer_provider(cfg, pool, base_provider=base, get_provider_func=fake_get)
    assert isinstance(obs, PooledProvider) and obs.priority == PRIORITY_OBSERVER and obs.pool is pool
    assert obs.provider is not base and obs.provider.session_id == "shared-session"
    assert made == ["opencode-go:deepseek-v4.1-flash-fast"]
    raw = factory.make_observer_provider(cfg, None, base_provider=base, get_provider_func=fake_get)
    assert raw is not base and raw.session_id == "shared-session"


def test_config_reads_hedge_list_from_explicit_file(tmp_path):
    path = tmp_path / "ripcord.toml"
    path.write_text(
        'provider = "opencode-go:deepseek-v4.1-flash-fast"\n'
        'hedge = ["opencode-go:deepseek-v4.1-flash", "opencode-go:deepseek-v4.1-flash-fast"]\n'
        "max_inflight = 3\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.provider == "opencode-go:deepseek-v4.1-flash-fast"
    assert cfg.hedge == ["opencode-go:deepseek-v4.1-flash", "opencode-go:deepseek-v4.1-flash-fast"]
    assert cfg.max_inflight == 3
