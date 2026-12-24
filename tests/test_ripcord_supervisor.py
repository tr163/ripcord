import asyncio

import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.ripcord.board import ActionRecord, Blackboard, Plan, Step
from freefall.ripcord.supervisor import (
    Supervisor,
    parse_plan_json,
    parse_supervision_json,
)
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame


class SeqProvider:
    supports_response_format = True

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800, response_format=None):
        self.calls.append((messages, images, response_format))
        yield self.responses.pop(0)


def test_parse_plan_and_supervision_json():
    assert parse_plan_json('```json\n{"steps": ["open app", {"title": "click save"}]}\n```') == [
        "open app",
        "click save",
    ]
    with pytest.raises(ValueError):
        parse_plan_json("no json")
    with pytest.raises(ValueError):
        parse_plan_json('{"steps": []}')

    plan = Plan(1.0, "goal", (Step(1, "a", "active"), Step(2, "b", "pending")), 1, 1)
    verdict = parse_supervision_json(
        '{"steps":[{"id":1,"status":"done","note":"ok"},{"id":2,"status":"active"}],'
        '"current":2,"guidance":"click b","task_completed":false,"note":"progress"}',
        plan,
    )
    assert verdict.statuses == {1: "done", 2: "active"}
    assert verdict.notes[1] == "ok" and verdict.current == 2
    assert verdict.guidance == "click b" and verdict.task_completed is False and verdict.note == "progress"


def test_supervisor_plans_reviews_and_updates_board():
    board = Blackboard()
    provider = SeqProvider(
        [
            '{"steps":["open 立创EDA","新建工程","放置降压电路","检查并保存"]}',
            '{"steps":[{"id":1,"status":"done","note":"opened"},{"id":2,"status":"active"}],'
            '"current":2,"guidance":"click New Project in the start page","task_completed":false,"note":"app is open"}',
        ]
    )
    sup = Supervisor(provider, board, clock=lambda: 10.0)

    async def go():
        plan = await sup.plan("打开立创EDA帮我画一个24V转5V的降压板")
        assert [s.title for s in plan.steps] == ["open 立创EDA", "新建工程", "放置降压电路", "检查并保存"]
        assert plan.steps[0].status == "active" and plan.steps[1].status == "pending"
        snap = board.snapshot()
        assert snap.plan == plan
        context = __import__("freefall.ripcord.board", fromlist=["render_context"]).render_context(snap)
        assert "[plan] goal=打开立创EDA帮我画一个24V转5V的降压板 current=1 steps=4" in context
        assert "[>] 1. open 立创EDA" in context and "[ ] 2. 新建工程" in context

        guidance = await sup.review(
            goal=plan.goal, turn=1, actions=[ActionRecord(t=1.0, line='open "立创EDA"', ok=True)]
        )
        assert guidance == "click New Project in the start page"
        snap2 = board.snapshot()
        assert [s.status for s in snap2.plan.steps] == ["done", "active", "pending", "pending"]
        assert snap2.plan.current == 2 and snap2.plan.revision == plan.revision + 1
        assert snap2.plan.steps[0].note == "opened" and snap2.plan.note == "app is open"
        messages, images, fmt = provider.calls[1]
        prompt = messages[0].content
        assert "Goal: 打开立创EDA帮我画一个24V转5V的降压板" in prompt
        assert 'open "立创EDA" -> ok' in prompt and "[plan]" in prompt
        assert fmt == {"type": "json_object"} and images == []
        # same goal reuses the existing plan without another model call
        again = await sup.plan(plan.goal)
        assert again == snap2.plan and len(provider.calls) == 2

    asyncio.run(go())


def test_supervisor_invalid_review_keeps_plan_and_invalid_plan_falls_back():
    board = Blackboard()
    provider = SeqProvider(['{"steps":["only step"]}', "garbage"])
    sup = Supervisor(provider, board, clock=lambda: 5.0)

    async def go():
        plan = await sup.plan("goal")
        assert len(plan.steps) == 1
        guidance = await sup.review(goal="goal", turn=1, actions=[])
        assert guidance is None
        assert board.snapshot().plan == plan  # untouched on parse failure

    asyncio.run(go())

    board2 = Blackboard()
    sup2 = Supervisor(SeqProvider(["not json at all"]), board2)
    plan2 = asyncio.run(sup2.plan("do something"))
    assert [s.title for s in plan2.steps] == ["do something"]
    assert "fallback" in plan2.note


class FakeSupervisor:
    def __init__(self, board):
        self.board = board
        self.plans = []
        self.reviews = []

    async def plan(self, goal):
        plan = Plan(
            t=0.0,
            goal=goal,
            steps=(Step(1, "open app", "active"), Step(2, "type hello", "pending")),
            current=1,
            revision=1,
        )
        self.board.publish_plan(plan)
        self.plans.append(goal)
        return plan

    async def review(self, *, goal, turn, actions, observation=None, frame=None):
        self.reviews.append((turn, [a.line for a in actions]))
        plan = self.board.snapshot().plan
        if turn >= 2:
            steps = (Step(1, "open app", "done"), Step(2, "type hello", "done"))
            current = None
            guidance = ""
        else:
            steps = (Step(1, "open app", "done"), Step(2, "type hello", "active"))
            current = 2
            guidance = "Now type hello in the editor."
        self.board.publish_plan(
            Plan(t=float(turn), goal=goal, steps=steps, current=current, revision=plan.revision + 1)
        )
        return guidance


def test_brain_supervisor_plan_and_guidance_reach_next_turn():
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0)))
    ks = KillSwitch()
    provider = FakeProvider(script=['click 10 10\n', 'done "ok"\n'], chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    board = Blackboard()
    supervisor = FakeSupervisor(board)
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
        supervisor=supervisor,
    )
    result = asyncio.run(brain.run("do the thing"))
    assert result.status == "done"
    assert supervisor.plans == ["do the thing"]
    assert supervisor.reviews[0][0] == 1 and supervisor.reviews[0][1] == ["click 10 10"]
    told = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "Supervisor (control agent) guidance: Now type hello in the editor." in told
    assert "[plan]" in told and "[x] 1. open app" in told and "[>] 2. type hello" in told
    final_plan = board.snapshot().plan
    assert [s.status for s in final_plan.steps] == ["done", "done"] and final_plan.current is None
