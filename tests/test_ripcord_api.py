import asyncio
import json

import pytest
from starlette.testclient import TestClient

from freefall.cli import build_parser
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.ripcord.api import create_app, event_stream
from freefall.ripcord.runtime import EventBus, RipcordRuntime
from freefall.types import DisplayGeometry, Frame


class FakeRuntime:
    def __init__(self):
        self.bus = EventBus()
        self.busy = False
        self.submitted = []
        self.stop_calls = 0
        self.stop_flags = []

    def status(self):
        return {"started": True, "busy": self.busy, "provider": "fake:demo", "dry_run": True}

    def board_dict(self):
        return {"enabled": True, "version": 3, "task": "t"}

    def history_events(self, **query):
        return [{"kind": "action", "query": query}]

    def submit_task(self, text):
        if not text.strip():
            raise ValueError("task text is empty")
        if self.busy:
            return {"id": "t2", "text": text.strip(), "state": "queued", "position": 1}
        self.submitted.append(text.strip())
        self.busy = True
        return {"id": "t1", "text": text.strip(), "state": "working"}

    async def stop(self, *, clear_queue: bool = True):
        self.stop_calls += 1
        self.stop_flags.append(clear_queue)
        self.busy = False
        return self.status()


def test_api_status_board_history_task_and_stop():
    fake = FakeRuntime()
    app = create_app(fake)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200 and "Ripcord" in index.text and "MISSION STREAM" in index.text
        css = client.get("/assets/app.css")
        assert css.status_code == 200 and "text/css" in css.headers["content-type"] and "--accent" in css.text
        js = client.get("/assets/app.js")
        assert js.status_code == 200 and "javascript" in js.headers["content-type"] and "EventSource" in js.text
        r = client.get("/api/status")
        assert r.status_code == 200 and r.json()["provider"] == "fake:demo"
        b = client.get("/api/board")
        assert b.status_code == 200 and b.json()["version"] == 3
        h = client.get("/api/history?kind=action,observation&last=5&text=x")
        assert h.json()["events"][0]["query"] == {
            "kinds": ["action", "observation"],
            "last": 5,
            "text": "x",
            "limit": None,
        }
        assert client.get("/api/history?last=abc").status_code == 400

        r = client.post("/api/task", json={"text": " open settings "})
        assert r.status_code == 202 and r.json() == {"id": "t1", "text": "open settings", "state": "working"}
        assert fake.submitted == ["open settings"]
        queued = client.post("/api/task", json={"text": "queued task"})
        assert queued.status_code == 202 and queued.json()["state"] == "queued" and queued.json()["position"] == 1
        assert client.post("/api/task", json={}).status_code == 400
        assert client.post("/api/task", content=b"not-json").status_code == 400
        fake.busy = False
        assert client.post("/api/task", json={"text": "  "}).status_code == 400
        s = client.post("/api/stop")
        assert s.status_code == 200 and fake.stop_calls == 1 and fake.stop_flags == [True]
        s2 = client.post("/api/stop", json={"clear_queue": False})
        assert s2.status_code == 200 and fake.stop_flags[-1] is False
        assert client.post("/api/stop", json={"clear_queue": "nope"}).status_code == 400
        missing = client.get("/api/nope")
        assert missing.status_code == 404 and missing.json() == {"error": "not found"}


def test_event_stream_sends_status_then_bus_events_and_unsubscribes():
    async def go():
        fake = FakeRuntime()
        gen = event_stream(fake, heartbeat_s=0.05)
        first = await gen.__anext__()
        assert first.startswith("data: ") and json.loads(first[6:])["type"] == "status"
        assert fake.bus.subscribers == 1
        fake.bus.publish({"type": "log", "line": "hello"})
        second = await gen.__anext__()
        assert json.loads(second[6:]) == {"type": "log", "line": "hello"}
        await gen.aclose()
        assert fake.bus.subscribers == 0

    asyncio.run(go())


def test_event_stream_heartbeat_when_idle():
    async def go():
        fake = FakeRuntime()
        gen = event_stream(fake, heartbeat_s=0.01)
        await gen.__anext__()
        beat = await gen.__anext__()
        assert beat == ": ping\n\n"
        await gen.aclose()

    asyncio.run(go())


def test_runtime_runs_two_tasks_and_publishes_events(tmp_path, monkeypatch):
    provider = FakeProvider(script=['click 10 10\ndone "one ok"\n', 'done "two ok"\n'], chunk=5)
    monkeypatch.setattr("freefall.ripcord.factory.get_provider", lambda spec, cfg: provider)
    cfg = Config(
        provider="fake:demo",
        decider="fake",
        stt="fake",
        data_dir=str(tmp_path),
        max_turns=2,
        ripcord_history=True,
    )
    runtime = RipcordRuntime(cfg, live=False, no_tap=True, use_capture=False)

    async def go():
        await runtime.start()
        q = runtime.bus.subscribe()
        runtime.ring.push(
            Frame(b"\xff\xd8jpeg", 1280, 831, runtime.clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0))
        )
        info = runtime.submit_task("first")
        assert info["state"] == "working" and runtime.status()["busy"] is True
        queued = runtime.submit_task("second")
        assert queued["state"] == "queued" and queued["position"] == 1
        duplicate = runtime.submit_task("second")
        assert duplicate["duplicate"] is True and duplicate["id"] == queued["id"]
        assert runtime.status()["queue_len"] == 1
        assert runtime.status()["queue"] == [{"id": queued["id"], "text": "second"}]
        await runtime.wait_task()
        assert runtime.status()["busy"] is False and runtime.status()["queue_len"] == 0
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        kinds = [e["type"] for e in events]
        assert "queued" in kinds and "log" in kinds and "task" in kinds and "result" in kinds
        results = [e for e in events if e["type"] == "result"]
        assert [(r["status"], r["summary"]) for r in results] == [("done", "one ok"), ("done", "two ok")]
        tasks = [e for e in events if e["type"] == "task"]
        assert [t["text"] for t in tasks] == ["first", "second"]
        assert runtime.board_dict()["task"] == "second"
        assert [a["line"] for a in runtime.board_dict()["actions"]][-1] == 'done "two ok"'
        assert len(runtime.history_events(kinds=["frame"])) == 2
        action_lines = [e["data"]["line"] for e in runtime.history_events(kinds=["action"])]
        assert action_lines[-3:] == ["click 10 10", 'done "one ok"', 'done "two ok"']
        assert runtime.status()["history"] is True
        assert runtime.status()["last_result"]["status"] == "done"
        assert runtime.status()["last_result"]["summary"] == "two ok"
        await runtime.close()
        assert runtime.started is False

    asyncio.run(go())


def test_runtime_auto_continues_long_task_after_segment_budget(tmp_path, monkeypatch):
    provider = FakeProvider(script=['click 10 10\n', 'done "finished after continue"\n'], chunk=5)
    monkeypatch.setattr("freefall.ripcord.factory.get_provider", lambda spec, cfg: provider)
    cfg = Config(provider="fake:demo", decider="fake", stt="fake", data_dir=str(tmp_path), max_turns=1)
    runtime = RipcordRuntime(cfg, live=False, no_tap=True, use_capture=False, max_continuations=2)

    async def go():
        await runtime.start()
        q = runtime.bus.subscribe()
        runtime.ring.push(
            Frame(b"\xff\xd8jpeg", 1280, 831, runtime.clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0))
        )
        assert runtime.submit_task("long task")["state"] == "working"
        await runtime.wait_task()
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        kinds = [e["type"] for e in events]
        assert "continuing" in kinds
        cont = next(e for e in events if e["type"] == "continuing")
        assert cont["segment"] == 2 and cont["max_segments"] == 3 and cont["reason"] == "max_turns"
        results = [e for e in events if e["type"] == "result"]
        assert len(results) == 1  # only the final combined result
        assert results[0]["status"] == "done" and results[0]["summary"] == "finished after continue"
        assert results[0]["turns"] == 2 and results[0]["commands"] == 2
        assert len(provider.calls) == 2
        assert runtime.status()["busy"] is False and runtime.status()["queue_len"] == 0
        await runtime.close()

    asyncio.run(go())


def test_runtime_auto_continues_after_stuck_and_resets_repeat_state(tmp_path, monkeypatch):
    from freefall.brain import RunResult

    provider = FakeProvider()
    monkeypatch.setattr("freefall.ripcord.factory.get_provider", lambda spec, cfg: provider)
    cfg = Config(provider="fake:demo", decider="fake", stt="fake", data_dir=str(tmp_path), max_turns=3)
    runtime = RipcordRuntime(cfg, live=False, no_tap=True, use_capture=False, max_continuations=1)

    class FakeBrain:
        def __init__(self):
            self.feedback = []
            self.feedback_seen = []
            self.calls = 0
            self._prev_actions = ["click 900 900"]
            self._repeat_streak = 2
            self._prev_done = True
            self.note_task_id = None

        async def run(self, text, **kwargs):
            self.calls += 1
            self.feedback_seen.append(list(self.feedback))
            if self.calls == 1:
                return RunResult("stuck", error="skipped a third attempt at the same actions: click 900 900", turns=3, commands=4)
            return RunResult("done", summary="recovered", turns=2, commands=3)

    async def go():
        await runtime.start()
        fake = FakeBrain()
        runtime.brain = fake
        q = runtime.bus.subscribe()
        assert runtime.submit_task("recover me")["state"] == "working"
        await runtime.wait_task()
        assert fake.calls == 2
        assert fake._prev_actions == [] and fake._repeat_streak == 0 and fake._prev_done is False
        assert any("previous attempt was stopped" in line for line in fake.feedback_seen[1])
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        cont = next(e for e in events if e["type"] == "continuing")
        assert cont["reason"] == "stuck" and cont["segment"] == 2 and cont["max_segments"] == 2
        results = [e for e in events if e["type"] == "result"]
        assert len(results) == 1 and results[0]["status"] == "done" and results[0]["summary"] == "recovered"
        assert results[0]["turns"] == 5 and results[0]["commands"] == 7
        await runtime.close()

    asyncio.run(go())


def test_runtime_rearms_killswitch_for_next_task(tmp_path, monkeypatch):
    provider = FakeProvider(script=['done "second ok"\n'], chunk=5)
    monkeypatch.setattr("freefall.ripcord.factory.get_provider", lambda spec, cfg: provider)
    cfg = Config(provider="fake:demo", decider="fake", stt="fake", data_dir=str(tmp_path), max_turns=2)
    runtime = RipcordRuntime(cfg, live=False, no_tap=True, use_capture=False)

    async def go():
        await runtime.start()
        q = runtime.bus.subscribe()
        runtime.ring.push(
            Frame(b"\xff\xd8jpeg", 1280, 831, runtime.clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0))
        )
        runtime.submit_task("first task")
        runtime.killswitch.trigger("Esc pressed twice")  # Esc-x2 during the new task
        await runtime.wait_task()
        assert provider.calls == []  # stopped before any planner turn
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        assert events[-1]["type"] == "status"
        results = [e for e in events if e["type"] == "result"]
        assert results[-1]["status"] == "stopped" and "Esc pressed twice" in (results[-1]["summary"] or "")

        # Next task re-arms the kill switch instead of being stopped at turn 0.
        assert runtime.submit_task("second task")["state"] == "working"
        await runtime.wait_task()
        while not q.empty():
            events.append(q.get_nowait())
        results = [e for e in events if e["type"] == "result"]
        assert results[-1]["status"] == "done" and results[-1]["summary"] == "second ok"
        assert runtime.killswitch.stopped is False and len(provider.calls) == 1
        await runtime.close()

    asyncio.run(go())


def test_runtime_stop_cancels_active_task_and_clears_queue(tmp_path, monkeypatch):
    script = "click 10 10\n" + "x" * 120 + '\ndone "slow"\n'
    provider = FakeProvider(script=[script, 'done "never"\n'], chunk=4, delay_s=0.05)
    monkeypatch.setattr("freefall.ripcord.factory.get_provider", lambda spec, cfg: provider)
    cfg = Config(provider="fake:demo", decider="fake", stt="fake", data_dir=str(tmp_path), max_turns=2)
    runtime = RipcordRuntime(cfg, live=False, no_tap=True, use_capture=False)

    async def go():
        await runtime.start()
        q = runtime.bus.subscribe()
        runtime.ring.push(
            Frame(b"\xff\xd8jpeg", 1280, 831, runtime.clock.now(), display=DisplayGeometry(1, 0, 0, 1512, 982, 2.0))
        )
        runtime.submit_task("slow task")
        runtime.submit_task("queued task")
        assert runtime.status()["queue_len"] == 1
        status = await runtime.stop()  # clear_queue defaults to True
        assert status["busy"] is False and status["queue_len"] == 0
        await runtime.wait_task()
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        assert "queue_clear" in [e["type"] for e in events]
        results = [e for e in events if e["type"] == "result"]
        assert results and results[-1]["status"] == "cancelled"
        tasks = [e for e in events if e["type"] == "task"]
        assert [t["text"] for t in tasks] == ["slow task"]  # queued task never started
        await runtime.close()

    asyncio.run(go())


def test_api_parser_live_and_no_confirm_flags():
    args = build_parser().parse_args(
        ["api", "--live", "--no-confirm", "--history", "--reasoning-effort", "none"]
    )
    assert args.live is True and args.no_confirm is True and args.history is True
    assert args.reasoning_effort == "none"
    gui = build_parser().parse_args(["api", "--open-ui", "--overlay", "--no-overlay"])
    assert gui.open_ui is True and gui.overlay is True and gui.no_overlay is True


def test_runtime_rejects_task_before_start():
    runtime = RipcordRuntime(Config(), live=False, no_tap=True, use_capture=False)
    with pytest.raises(RuntimeError, match="not started"):
        runtime.submit_task("hi")
