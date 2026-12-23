import asyncio

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.ripcord import factory
from freefall.ripcord.board import Blackboard
from freefall.ripcord.reflector import PostActionReflector
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame


class ReflectScript:
    supports_response_format = True

    def __init__(self, responses=()):
        self.responses = list(responses)
        self.calls = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800, response_format=None):
        self.calls.append((messages, images, response_format))
        yield self.responses.pop(0) if self.responses else '{"task_completed":false,"should_continue":true}'


class BrokenReflector:
    supports_response_format = False

    def __init__(self):
        self.calls = 0

    async def stream(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("reflector down")
        yield ""  # pragma: no cover


def make(script, reflect_provider, **kw):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0)))
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    board = Blackboard()
    reflector = PostActionReflector(reflect_provider, board, clock=clock.now)
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=kw.get("max_turns", 3)),
        printer=lambda msg: None,
        board=board,
        reflector=reflector,
    )
    return brain, provider, board


def test_brain_reflector_ends_run_on_verified_completion():
    response = '{"task_completed":true,"should_continue":false,"next_action_plan":"","note":"click landed"}'
    rp = ReflectScript([response])
    brain, provider, board = make("click 10 10\n", rp)
    result = asyncio.run(brain.run("click save"))
    assert result.status == "done" and result.summary == "click landed"
    assert len(provider.calls) == 1  # no second planner turn needed
    assert len(rp.calls) == 1
    messages, images, fmt = rp.calls[0]
    prompt = messages[1].content
    assert "Goal: click save" in prompt and "click 10 10 -> ok (queued)" in prompt
    assert len(images) == 1 and images[0].jpeg == b"\xff\xd8jpeg"
    assert fmt == {"type": "json_object"}
    snap = board.snapshot()
    assert snap.reflection is not None and snap.reflection.task_completed is True
    assert snap.reflection.note == "click landed"


def test_brain_reflector_feedback_reaches_next_planner_turn():
    rp = ReflectScript(
        ['{"task_completed":false,"should_continue":true,"next_action_plan":"press return next","note":"not yet"}']
    )
    brain, provider, board = make(['click 10 10\n', 'done "ok"\n'], rp)
    result = asyncio.run(brain.run("click save"))
    assert result.status == "done"
    assert len(provider.calls) == 2
    second_ctx = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "Low-thinking reflector" in second_ctx and "press return next" in second_ctx
    assert board.snapshot().reflection is not None
    assert board.snapshot().reflection.should_continue is True


def test_brain_reflector_is_skipped_when_planner_already_emitted_done():
    rp = ReflectScript(["unused"])
    brain, provider, board = make('done "ok"\n', rp)
    result = asyncio.run(brain.run("finish"))
    assert result.status == "done"
    assert rp.calls == []


def test_brain_reflector_failure_does_not_end_the_run():
    rp = BrokenReflector()
    brain, provider, board = make(['click 10 10\n', 'done "ok"\n'], rp)
    result = asyncio.run(brain.run("click save"))
    assert result.status == "done" and rp.calls == 1
    assert len(provider.calls) == 2


class DummyProvider:
    def __init__(self, name, session_id=None):
        self.name = name
        if session_id is not None:
            self.session_id = session_id


def test_make_reflector_uses_low_effort_and_shares_go_session(monkeypatch):
    seen = {}
    low = DummyProvider("low", session_id="fresh")
    base = DummyProvider("base", session_id="shared-session")

    def fake_get(spec, cfg):
        seen["spec"] = spec
        seen["effort"] = cfg.reasoning_effort
        return low

    board = Blackboard()
    reflector = factory.make_reflector(
        Config(provider="opencode-go:deepseek-v4.1-flash-fast"),
        board,
        base_provider=base,
        get_provider_func=fake_get,
    )
    assert isinstance(reflector, PostActionReflector) and reflector.board is board
    assert seen == {"spec": "opencode-go:deepseek-v4.1-flash-fast", "effort": "low"}
    assert low.session_id == "shared-session"
