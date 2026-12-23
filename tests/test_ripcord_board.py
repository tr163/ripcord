import asyncio

import pytest

from freefall.providers.base import ProviderError
from freefall.ripcord.board import (
    ActionRecord,
    Blackboard,
    FrameMark,
    Observation,
    render_context,
)
from freefall.ripcord.listener import QUEUE, RESTART, START, Listener
from freefall.ripcord.observer import WorldObserver, observe_frames, parse_observation
from freefall.capture.ring import FrameRing
from freefall.types import Frame


def test_blackboard_versions_and_snapshot():
    b = Blackboard(max_actions=3)
    assert b.snapshot().version == 0
    b.set_task("打开 B 站")
    v1 = b.publish_frame(FrameMark(seq=1, t=1.0, width=100, height=50))
    assert v1 == b.version
    snap = b.snapshot()
    assert snap.task == "打开 B 站"
    assert snap.frame.seq == 1 and snap.frame.width == 100
    # snapshots are immutable
    with pytest.raises(Exception):
        snap.task = "x"  # type: ignore[misc]
    assert b.version == 2


def test_blackboard_observation_latest_wins():
    b = Blackboard()
    newer = Observation(t=5.0, frame_seq=2, summary="new")
    older = Observation(t=4.0, frame_seq=1, summary="old")
    b.publish_observation(newer)
    v = b.version
    b.publish_observation(older)
    assert b.version == v
    assert b.snapshot().observation.summary == "new"


def test_blackboard_intent_revisions_and_action_trim():
    b = Blackboard(max_actions=2)
    i1 = b.submit_intent("帮", source="voice", final=False, t=1.0)
    i2 = b.submit_intent("帮我打开", source="voice", final=True, t=2.0)
    assert (i1.revision, i2.revision) == (1, 2)
    assert b.snapshot().intent.final is True
    for n in range(4):
        b.record_action(ActionRecord(t=float(n), line=f"click {n} 1"))
    actions = b.snapshot().actions
    assert len(actions) == 2 and [a.line for a in actions] == ["click 2 1", "click 3 1"]
    with pytest.raises(Exception):
        actions[0].line = "x"  # type: ignore[misc]


def test_render_context_contains_board_facts():
    b = Blackboard()
    b.set_task("find a video")
    b.submit_intent("open bilibili", source="text", final=True, t=2.0)
    b.publish_observation(
        Observation(
            t=1.5,
            frame_seq=3,
            app="Edge",
            summary="search page",
            elements=({"name": "搜索", "role": "button", "x": 500, "y": 120},),
            changes=("results loaded",),
        )
    )
    b.record_action(ActionRecord(t=3.0, line="click 10 20", ok=True))
    b.record_action(ActionRecord(t=3.1, line="type hi", ok=False, detail="refused"))
    text = render_context(b.snapshot())
    assert "[task] find a video" in text
    assert "[user:text:final] open bilibili" in text
    assert "search page" in text and "button '搜索'@(500,120)" in text
    assert "ok click 10 20" in text and "FAIL type hi (refused)" in text


def test_listener_typed_input_starts_and_preempts():
    li = Listener()
    d = li.text_submit("open edge", 0.0)
    assert (d.kind, d.text) == (START, "open edge")
    li.begin_turn("open edge", 0.0)
    d2 = li.text_submit("open notepad", 1.0)
    assert d2.kind == RESTART and d2.text == "open notepad"
    assert li.text_submit("   ", 2.0) is None


def test_listener_voice_partial_starts_restarts_coalesces_and_queues():
    li = Listener(coalesce_s=0.25)
    # no active turn: first partial starts immediately
    d = li.voice_partial("帮我", 0.0)
    assert d.kind == START and d.text == "帮我"
    li.begin_turn("帮我", 0.0)
    # new partial before commands emitted, inside coalesce window -> pending
    assert li.voice_partial("帮我打开", 0.1) is None
    assert li.pending
    assert li.flush(0.2) is None  # still inside window
    d = li.flush(0.26)
    assert d.kind == RESTART and d.text == "帮我打开"
    li.begin_turn("帮我打开", 0.26)
    # after window, partial restarts immediately
    d = li.voice_partial("帮我打开浏览器", 0.6)
    assert d.kind == RESTART and d.text == "帮我打开浏览器"
    li.begin_turn("帮我打开浏览器", 0.6)
    # once the actor emitted a command, partials queue instead of restarting
    li.mark_emitted()
    d = li.voice_partial("然后搜索", 0.7)
    assert d.kind == QUEUE and d.text == "然后搜索"
    li.end_turn()
    d = li.voice_partial("新的指令", 1.0)
    assert d.kind == START


def test_listener_voice_final_preempts_unless_unchanged_after_emit():
    li = Listener()
    d = li.voice_final("打开记事本", 0.0)
    assert d.kind == START
    li.begin_turn("打开记事本", 0.0)
    d = li.voice_final("打开记事本", 0.5)
    assert d.kind == RESTART  # final before any command emitted still refreshes the turn
    li.begin_turn("打开记事本", 0.5)
    li.mark_emitted()
    d = li.voice_final("打开记事本", 0.9)
    assert d.kind == QUEUE
    d = li.voice_final("打开计算器", 1.2)
    assert d.kind == RESTART and d.text == "打开计算器"


def test_parse_observation_handles_fences_and_clamps():
    text = (
        '```json\n{"app":"Edge","summary":"ok","elements":'
        '[{"name":"Go","role":"button","x":1200,"y":-5}],"changes":["loaded"]}\n```'
    )
    obs = parse_observation(text, t=1.0, frame_seq=4)
    assert obs.app == "Edge" and obs.frame_seq == 4
    assert obs.elements[0]["x"] == 1000 and obs.elements[0]["y"] == 0
    with pytest.raises(ValueError):
        parse_observation("not json at all", t=1.0, frame_seq=None)


class FakeObserverProvider:
    name = "fake:observer"

    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        self.calls.append((messages, images, max_tokens))
        for c in self.chunks:
            yield c


def test_world_observer_writes_board():
    board = Blackboard()
    frame = Frame(b"jpeg", 8, 6, 0.0)
    provider = FakeObserverProvider(
        ['{"app":"记事本","summary":"空白文档",', '"elements":[],"changes":["new window"]}']
    )
    obs = asyncio.run(WorldObserver(provider, board).observe(frame, seq=7, t=9.0))
    assert obs.app == "记事本" and obs.frame_seq == 7 and obs.t == 9.0
    assert board.snapshot().observation == obs
    assert provider.calls[0][1] == [frame]


def test_world_observer_empty_reply_raises_and_does_not_write():
    board = Blackboard()
    frame = Frame(b"jpeg", 8, 6, 0.0)
    with pytest.raises(ProviderError):
        asyncio.run(WorldObserver(FakeObserverProvider([]), board).observe(frame, seq=1))
    assert board.snapshot().observation is None


def test_observe_frames_background_loop_observes_new_frames():
    async def go():
        board = Blackboard()
        ring = FrameRing()
        provider = FakeObserverProvider(
            ['{"app":"Edge","summary":"search page","elements":[],"changes":[]}']
        )
        task = asyncio.create_task(observe_frames(board, ring, provider, poll_s=0.01))
        try:
            await asyncio.sleep(0.03)
            assert board.snapshot().observation is None
            ring.push(Frame(b"jpeg", 8, 6, 1.0))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if board.snapshot().observation is not None:
                    break
            obs = board.snapshot().observation
            assert obs is not None and obs.summary == "search page"
            assert provider.calls[0][1][0].width == 8
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
