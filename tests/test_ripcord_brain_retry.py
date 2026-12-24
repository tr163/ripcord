import asyncio

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame


def test_brain_reuse_does_not_leak_previous_done_summary_into_next_task():
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0)))
    ks = KillSwitch()
    provider = FakeProvider(script=['done "first ok"\n', 'click 10 10\n', 'done "second ok"\n'], chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=3),
        printer=lambda msg: None,
    )
    first = asyncio.run(brain.run("first task"))
    assert first.status == "done" and first.summary == "first ok"
    second = asyncio.run(brain.run("second task"))
    assert second.status == "done" and second.summary == "second ok"
    assert second.turns == 2 and second.commands == 2  # click, then done — not stopped by stale summary
    assert len(provider.calls) == 3


def test_empty_planner_reply_is_retried_once_instead_of_ending_run():
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0)))
    ks = KillSwitch()
    provider = FakeProvider(script=["", 'done "ok"\n'], chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=2),
        printer=lambda msg: None,
    )
    result = asyncio.run(brain.run("empty reply test"))
    assert result.status == "done" and result.turns == 1
    assert len(provider.calls) == 2  # empty reply, then retried turn
