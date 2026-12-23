import asyncio

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.cli import build_parser, normalize_argv
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.ripcord.board import Blackboard
from freefall.ripcord.chat import chat_loop
from freefall.ripcord.history import HistoryStore
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.tasks import TaskStore
from freefall.types import DisplayGeometry, Frame


def _brain(tmp_path, script):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0)))
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    history = HistoryStore(tmp_path / "hist")
    board = Blackboard(history=history)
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
        board=board,
    )
    tasks = TaskStore(tmp_path / "tasks.sqlite")
    return brain, tasks, provider, history


def test_chat_loop_runs_tasks_and_slash_commands(tmp_path):
    brain, tasks, provider, history = _brain(tmp_path, ['click 10 10\ndone "ok"\n'])
    history.record("action", t=1.0, line="previous action", ok=True)
    lines = iter(["click Save", "/help", "/history", "/unknown", "   ", "/quit", "never read"])
    prompts = []
    output = []

    async def read_line(prompt):
        prompts.append(prompt)
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    rc = asyncio.run(chat_loop(brain, tasks, output.append, read_line=read_line, history=history))
    text = "\n".join(output)
    assert rc == 0
    assert len(provider.calls) == 1  # only "click Save" reached the planner
    assert prompts == ["ripcord> "] * 6  # stopped at /quit, never read "never read"
    assert "Ripcord chat" in text
    assert "task: click Save" in text
    assert "result: done after 1 turn(s), 2 command(s): ok" in text
    assert "/history" in text and "/quit" in text  # help text
    assert "previous action" in text  # /history output
    assert "unknown command '/unknown'" in text
    assert tasks.list()  # the chat's task was recorded


def test_chat_loop_eof_exits_cleanly(tmp_path):
    brain, tasks, provider, history = _brain(tmp_path, 'done "unused"\n')
    output = []

    async def read_line(prompt):
        raise EOFError

    rc = asyncio.run(chat_loop(brain, tasks, output.append, read_line=read_line))
    assert rc == 0 and provider.calls == []
    assert any("Ripcord chat" in line for line in output)


def test_chat_loop_history_off_message(tmp_path):
    brain, tasks, provider, history = _brain(tmp_path, 'done "unused"\n')
    responses = iter(["/history", "/quit"])
    output = []

    async def read_line(prompt):
        return next(responses)

    asyncio.run(chat_loop(brain, tasks, output.append, read_line=read_line))
    assert any("history is off" in line for line in output)


def test_chat_argv_redirect_and_flag():
    assert normalize_argv(["chat", "--provider", "x:y"]) == ["run", "--provider", "x:y", "--chat"]
    assert normalize_argv(["gui", "--port", "8793"]) == ["api", "--port", "8793", "--open-ui"]
    assert normalize_argv(["run", "--text", "hi"]) == ["run", "--text", "hi"]
    assert normalize_argv(["doctor"]) == ["doctor"]
    args = build_parser().parse_args(["run", "--chat"])
    assert args.chat is True
    gui = build_parser().parse_args(normalize_argv(["gui"]))
    assert gui.cmd == "api" and gui.open_ui is True
