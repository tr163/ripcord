import asyncio
import json

from freefall.cli import build_parser
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.ripcord.board import Blackboard, Observation
from freefall.server.session import Session
from freefall.types import Frame


class WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        if isinstance(raw, str):
            self.sent.append(json.loads(raw))


def test_session_brain_uses_pooled_provider_shared_board_and_history(tmp_path, monkeypatch):
    provider = FakeProvider(script=['click 10 10\n', 'done "ok"\n'], chunk=5)
    called = []

    def fake_get(spec, cfg):
        called.append(spec)
        return provider

    monkeypatch.setattr("freefall.server.session.get_provider", fake_get)
    cfg = Config(provider="fake:demo", decider="fake", stt="fake", data_dir=str(tmp_path), ripcord_history=True)

    async def run():
        session = Session(cfg)  # local session: WireSink executes on its dry-run backend
        try:
            assert isinstance(session.board, Blackboard) and session.board.history is not None
            session.ring.push(Frame(b"\xff\xd8jpeg", 128, 96, session.clock.now()))
            session.board.publish_observation(Observation(t=0.1, app="Editor", summary="server board test"))
            brain = session.brain()
            assert brain.board is session.board
            assert brain.provider.ripcord_pool is not None
            assert brain.provider.provider is provider and called == ["fake:demo"]
            result = await brain.run("serve task")
            assert result.status == "done"
            snap = session.board.snapshot()
            assert snap.task == "serve task" and snap.frame is not None
            assert [a.line for a in snap.actions] == ["click 10 10", 'done "ok"']
            told = "\n".join(str(m.content) for m in provider.calls[0]["messages"])
            assert "[ripcord board]" in told and "server board test" in told
            assert len(session.board.history.recall(kinds=["frame"])) == 2
        finally:
            await session.close()

    asyncio.run(run())


def test_serve_session_starts_and_stops_observer(monkeypatch):
    async def run():
        started = asyncio.Event()

        async def fake_observe(board, ring, provider, **kw):
            started.set()
            try:
                await asyncio.Future()
            finally:
                pass

        monkeypatch.setattr("freefall.ripcord.observer.observe_frames", fake_observe)
        provider = FakeProvider()
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: provider)
        cfg = Config(provider="fake:demo", decider="fake", stt="fake", ripcord_observer=True)

        session = Session(cfg, ws=WS())
        try:
            assert isinstance(session.board, Blackboard) and session.board.history is None
            session.ring.push(Frame(b"\xff\xd8jpeg", 8, 8, session.clock.now()))
            session.brain()
            await asyncio.wait_for(started.wait(), 1.0)
            assert session._observer_task is not None and not session._observer_task.done()
        finally:
            await session.close()
        assert session._observer_task.done()

    asyncio.run(run())


def test_serve_parser_accepts_observer_and_history_flags():
    args = build_parser().parse_args(["serve", "--observer", "--history"])
    assert args.observer is True and args.history is True
