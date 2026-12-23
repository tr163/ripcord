import asyncio

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.ripcord.board import Blackboard, Observation
from freefall.ripcord.history import HistoryStore
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame


def test_brain_reads_and_writes_shared_blackboard(tmp_path):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0)))
    history = HistoryStore(tmp_path / "hist")
    board = Blackboard(history=history)
    board.publish_observation(Observation(t=0.0, app="Editor", summary="blank editor"))
    ks = KillSwitch()
    provider = FakeProvider(script=['click 10 10\n', 'done "ok"\n'], chunk=5)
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
        board=board,
    )
    result = asyncio.run(brain.run("test board"))
    assert result.status == "done"
    snap = board.snapshot()
    assert snap.task == "test board"
    assert snap.frame is not None and snap.frame.width == 1280 and snap.frame.jpeg_size > 0
    assert [a.line for a in snap.actions] == ["click 10 10", 'done "ok"']
    assert all(a.ok and a.detail == "queued" for a in snap.actions)
    assert snap.observation is not None and snap.observation.summary == "blank editor"
    told = "\n".join(str(m.content) for m in provider.calls[0]["messages"])
    assert "[ripcord board]" in told
    assert "blank editor" in told
    told2 = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "click 10 10" in told2  # second turn sees the recorded action
    # history archive persisted the frame JPEG and the action/task events
    frames = history.recall(kinds=["frame"])
    assert len(frames) == 2  # two planner turns, one archived frame each
    import pathlib

    assert pathlib.Path(frames[0].data["path"]).read_bytes() == b"\xff\xd8jpeg"
    assert history.recall(kinds=["task"])[0].data["task"] == "test board"
    assert [e.data["line"] for e in history.recall(kinds=["action"])] == ["click 10 10", 'done "ok"']
