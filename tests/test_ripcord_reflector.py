import asyncio

import pytest

from freefall.providers.base import Frame
from freefall.ripcord.board import ActionRecord, Blackboard, Observation, render_context
from freefall.ripcord.history import HistoryStore
from freefall.ripcord.reflector import (
    PostActionReflector,
    ReflectionDecision,
    parse_recall_directive,
    parse_reflection_json,
)


def test_parse_reflection_json_accepts_fences_prose_and_aliases():
    raw = '```json\n{"task_completed": true, "should_continue": false, "next_action_plan": "", "note": "done"}\n```'
    d = parse_reflection_json(raw, t=1.0)
    assert d == ReflectionDecision(True, False, "", "done", 1.0)
    prose = 'Here is my verdict: {"task_completed": false, "need_continue": true, "next_step": "click Save"} thanks'
    d2 = parse_reflection_json(prose)
    assert d2.task_completed is False and d2.should_continue is True and d2.next_action_plan == "click Save"
    with pytest.raises(ValueError):
        parse_reflection_json("no json here")
    with pytest.raises(ValueError, match="boolean"):
        parse_reflection_json('{"task_completed": "yes", "should_continue": true}')


class FakeReflectProvider:
    name = "fake:reflect"

    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800, response_format=None):
        self.calls.append((messages, images, max_tokens))
        for c in self.chunks:
            yield c


def test_reflector_prompt_contains_goal_actions_observation_and_board():
    board = Blackboard()
    obs = Observation(t=1.0, app="Editor", summary="saved banner visible", changes=("banner shown",))
    board.publish_observation(obs)
    board.record_action(ActionRecord(t=2.0, line="click 10 10", ok=True, detail="queued"))
    provider = FakeReflectProvider(
        ['{"task_completed": true, "should_continue": false, "next_action_plan": "", "note": "banner visible"}']
    )
    frame = Frame(b"jpeg", 100, 50, 3.0)
    reflector = PostActionReflector(provider, board, clock=lambda: 9.0)
    decision = asyncio.run(
        reflector.evaluate(
            goal="click Save", step=2, actions=[ActionRecord(t=2.0, line="click 10 10", ok=True)], frame=frame
        )
    )
    assert decision == ReflectionDecision(True, False, "", "banner visible", 9.0)
    messages, images, _ = provider.calls[0]
    prompt = messages[1].content
    assert "Goal: click Save" in prompt and "Completed step: 2" in prompt
    assert "click 10 10 -> ok" in prompt and "saved banner visible" in prompt
    assert "[ripcord board]" not in prompt  # render_context has no header; board content is included directly
    assert "[recent actions]" in prompt and "banner visible" in prompt
    assert images == [frame]
    snap = board.snapshot()
    assert snap.reflection is not None and snap.reflection.task_completed is True
    assert snap.reflection.step == 2 and snap.reflection.goal == "click Save"
    assert "[reflector] done step=2" in render_context(snap)


def test_parse_recall_directive_variants():
    assert parse_recall_directive("click Save") is None
    assert parse_recall_directive("recall_history") == {}
    assert parse_recall_directive("recall_history last 5") == {"last": 5}
    assert parse_recall_directive("recall_history action") == {"kinds": ["action"]}
    assert parse_recall_directive("recall_history Save button") == {"text": "Save button"}
    assert parse_recall_directive("recall_history last x") == {}


class SeqReflectProvider:
    name = "fake:seq"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800, response_format=None):
        self.calls.append((messages, images, response_format))
        text = self.responses.pop(0) if self.responses else '{"task_completed":false,"should_continue":false}'
        yield text


def test_reflector_recall_history_round_trip(tmp_path):
    history = HistoryStore(tmp_path, clock=lambda: 10.0)
    board = Blackboard(history=history)
    board.record_action(ActionRecord(t=1.0, line="click 10 10", ok=True, detail="queued"))
    history.save_frame(Frame(b"hist-jpg", 64, 32, 0.5, seq=3))
    provider = SeqReflectProvider(
        [
            '{"task_completed":false,"should_continue":true,"next_action_plan":"recall_history action"}',
            '{"task_completed":true,"should_continue":false,"next_action_plan":"","note":"seen in history"}',
        ]
    )
    current = Frame(b"cur-jpg", 100, 50, 9.0)
    decision = asyncio.run(
        PostActionReflector(provider, board, clock=lambda: 20.0).evaluate(goal="g", step=2, frame=current)
    )
    assert decision.task_completed is True and decision.note == "seen in history"
    assert len(provider.calls) == 2
    first_prompt = provider.calls[0][0][1].content
    assert "History archive is available" in first_prompt
    assert provider.calls[0][1] == [current]
    second_prompt = provider.calls[1][0][1].content
    assert "[RECALLED HISTORY for 'recall_history action']" in second_prompt
    assert "click 10 10 -> ok (queued)" in second_prompt
    assert "recalled historical screenshot(s) are attached as the first image(s)" in second_prompt
    images = provider.calls[1][1]
    assert len(images) == 2 and images[0].jpeg == b"hist-jpg" and images[1].jpeg == b"cur-jpg"
    assert provider.calls[1][2] is None  # fake has no supports_response_format flag, so no response_format


def test_reflector_recall_rounds_are_bounded(tmp_path):
    store = HistoryStore(tmp_path)
    board = Blackboard(history=store)
    repeated = '{"task_completed":false,"should_continue":true,"next_action_plan":"recall_history last 1"}'
    provider = SeqReflectProvider([repeated, repeated, repeated])
    decision = asyncio.run(
        PostActionReflector(provider, board, max_recall_rounds=1, clock=lambda: 5.0).evaluate(goal="g", step=1)
    )
    assert len(provider.calls) == 2
    assert decision.next_action_plan == "recall_history last 1"
    assert board.snapshot().reflection is not None


def test_reflector_invalid_json_falls_back_conservatively_and_records_board():
    board = Blackboard()
    provider = FakeReflectProvider(["not json"])
    decision = asyncio.run(PostActionReflector(provider, board, clock=lambda: 5.0).evaluate(goal="g", step=1))
    assert decision.task_completed is False and decision.should_continue is True
    assert "invalid reflection JSON" in decision.note
    ref = board.snapshot().reflection
    assert ref is not None and ref.task_completed is False and ref.should_continue is True
    assert "Inspect the latest" in ref.next_action_plan
