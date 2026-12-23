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

    def status(self):
        return {"started": True, "busy": self.busy, "provider": "fake:demo", "dry_run": True}

    def board_dict(self):
        return {"enabled": True, "version": 3, "task": "t"}

    def history_events(self, **query):
        return [{"kind": "action", "query": query}]

    def submit_task(self, text):
        if self.busy:
            raise RuntimeError("busy: a task is already running")
        if not text.strip():
            raise ValueError("task text is empty")
        self.submitted.append(text.strip())
        self.busy = True
        return {"id": "t1", "text": text.strip(), "state": "working"}

    async def stop(self):
        self.stop_calls += 1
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
        assert client.post("/api/task", json={"text": "x"}).status_code == 409  # busy
        assert client.post("/api/task", json={}).status_code == 400
        assert client.post("/api/task", content=b"not-json").status_code == 400
        fake.busy = False
        assert client.post("/api/task", json={"text": "  "}).status_code == 400
        s = client.post("/api/stop")
        assert s.status_code == 200 and fake.stop_calls == 1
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
        with pytest.raises(RuntimeError, match="busy"):
            runtime.submit_task("second")
        await runtime.wait_task()
        assert runtime.status()["busy"] is False
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        kinds = [e["type"] for e in events]
        assert "task" in kinds and "log" in kinds and "result" in kinds
        result = [e for e in events if e["type"] == "result"][-1]
        assert result["status"] == "done" and result["summary"] == "one ok"
        assert runtime.board_dict()["task"] == "first"
        assert [a["line"] for a in runtime.board_dict()["actions"]] == ["click 10 10", 'done "one ok"']
        assert len(runtime.history_events(kinds=["frame"])) == 1
        assert runtime.history_events(kinds=["action"])[-1]["data"]["line"] == 'done "one ok"'
        assert runtime.status()["history"] is True

        runtime.submit_task("second")
        await runtime.wait_task()
        while not q.empty():
            events.append(q.get_nowait())
        result2 = [e for e in events if e["type"] == "result"][-1]
        assert result2["status"] == "done" and result2["summary"] == "two ok"
        await runtime.close()
        assert runtime.started is False

    asyncio.run(go())


def test_api_parser_live_and_no_confirm_flags():
    args = build_parser().parse_args(["api", "--live", "--no-confirm", "--history"])
    assert args.live is True and args.no_confirm is True and args.history is True


def test_runtime_rejects_task_before_start():
    runtime = RipcordRuntime(Config(), live=False, no_tap=True, use_capture=False)
    with pytest.raises(RuntimeError, match="not started"):
        runtime.submit_task("hi")
