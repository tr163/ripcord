"""In-process Ripcord runtime behind the local control API and future desktop GUI.

It owns one persistent Brain-like setup (provider pool, capture ring, shared
blackboard/history, Observer, Reflector, safety gate, executor) and runs one
task at a time. Events (log lines, task start, result, status, observer,
reflection) are published on an in-process pub/sub bus and fanned out by the
HTTP/SSE API.
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import asdict
from pathlib import Path


class EventBus:
    """Tiny fan-out pub/sub: each subscriber gets its own bounded queue."""

    def __init__(self, *, max_queue: int = 500) -> None:
        self._max_queue = max_queue
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event: dict) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)


class RuntimePrinter:
    """Callable printer for Brain; mirrors lines to the event bus."""

    def __init__(self, clock, bus: EventBus) -> None:
        self.clock = clock
        self.bus = bus
        self._start = clock.now()
        self.lines: list[str] = []

    def __call__(self, msg: str) -> None:
        self.raw(msg)

    def raw(self, msg: str) -> None:
        line = f"[{self.clock.now() - self._start:7.3f}] {msg}"
        self.lines.append(line)
        if len(self.lines) > 1000:
            del self.lines[: len(self.lines) - 1000]
        self.bus.publish({"type": "log", "line": line})


class RipcordRuntime:
    """Persistent runtime: start once, submit tasks, stop/close."""

    def __init__(
        self,
        cfg,
        *,
        live: bool = False,
        no_tap: bool = True,
        use_capture: bool = True,
        max_continuations: int = 2,
    ) -> None:
        self.cfg = cfg
        self.live = bool(live)
        self.no_tap = bool(no_tap)
        self.use_capture = bool(use_capture)
        self.max_continuations = max(0, int(max_continuations))
        self.bus = EventBus()
        self.started = False
        self.busy = False
        self.clock = None
        self.ring = None
        self.board = None
        self.history = None
        self.provider = None
        self.supervisor = None
        self.brain = None
        self.killswitch = None
        self.executor = None
        self.capturer = None
        self.monitor = None
        self.tasks = None
        self.tele = None
        self.printer = None
        self._observer_task = None
        self._observer_stop = None
        self._active_task: asyncio.Task | None = None
        self._active_task_id: str | None = None
        self._queue: list[dict] = []
        self.last_result: dict | None = None
        self._closing = False
        self._started_at: float | None = None
        self._history_dir: str | None = None

    # ------------------------------------------------------------------ setup
    async def start(self) -> None:
        if self.started:
            return
        from ..act.ax import element_chain
        from ..act.backend import make_input_backend
        from ..act.executor import Executor
        from ..act.focus import make_front_app
        from ..brain import Brain, BrainConfig
        from ..capture.backends import make_backend
        from ..capture.capturer import Capturer
        from ..capture.displays import cursor_position, pick_display
        from ..capture.gate import ChangeGate
        from ..capture.ring import FrameRing
        from ..clock import SessionClock
        from ..decide import get_decider
        from ..ripcord.board import Blackboard
        from ..ripcord.factory import make_observer_provider, make_provider, make_reflector, make_supervisor
        from ..ripcord.history import HistoryStore
        from ..safety import KillSwitch, SafetyGate, terminal_confirm
        from ..tasks import TaskStore
        from ..telemetry import Telemetry
        from .observer import observe_frames

        cfg = self.cfg
        self.clock = clock = SessionClock()
        self.tele = tele = Telemetry(cfg.runs_dir, clock)
        self.printer = RuntimePrinter(clock, self.bus)
        out = self.printer
        from .. import __version__
        from ..cli import _vendor_has_key

        self.provider = provider = make_provider(cfg)
        decider_spec = cfg.decider
        if not _vendor_has_key(cfg, decider_spec):
            decider_spec = "local"
        decider = get_decider(decider_spec, cfg)
        out(f"provider={provider.name} decider={getattr(decider, 'name', decider_spec)}")
        tele.event(
            "session",
            version=__version__,
            live=self.live,
            provider=provider.name,
            decider=decider_spec,
            config={k: v for k, v in cfg.public_dict().items() if k not in {"key_envs", "base_urls"}},
        )

        self.ring = ring = FrameRing(cfg.ring_size)
        self.capturer = None
        if self.use_capture:
            try:
                display = pick_display(cfg.display)
                backend = make_backend("auto", cfg.exclude_bundle_ids)
            except Exception as exc:
                raise RuntimeError(f"capture unavailable: {exc}") from exc
            killswitch = KillSwitch()
            loop = asyncio.get_running_loop()

            def capture_lost() -> None:
                killswitch.trigger("screen capture failed")
                loop.call_soon_threadsafe(self.executor.release_all if self.executor else (lambda: None))

            self.capturer = Capturer(
                backend,
                display,
                clock,
                ring,
                fps=cfg.fps,
                max_edge=cfg.max_edge,
                jpeg_quality=cfg.jpeg_quality,
                gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
                on_capture_lost=capture_lost,
            )
        else:
            killswitch = KillSwitch()
        self.killswitch = killswitch
        self.executor = Executor(
            make_input_backend(self.live),
            clock,
            killswitch,
            live=self.live,
            local_open=True,
            open_cooldown_s=30.0,
            dedupe_clicks=True,
            max_same_clicks=2,
            click_window_s=15.0,
        )
        if self.capturer is not None:
            self.capturer.start()

        gate = SafetyGate(
            decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode=cfg.risk_check,
            confirm=terminal_confirm,
            live=self.live,
            confirmations=cfg.confirmations,
            fast_path=cfg.risk_fast_path,
        )
        self.tasks = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)

        self.history = None
        if getattr(cfg, "ripcord_history", False):
            history_dir = Path(cfg.data_dir) / "ripcord" / time.strftime("session-%Y%m%d-%H%M%S")
            self.history = HistoryStore(history_dir)
            self._history_dir = str(history_dir)
            out(f"history: {history_dir}")
        use_reflector = bool(getattr(cfg, "ripcord_reflector", False))
        use_supervisor = bool(getattr(cfg, "ripcord_supervisor", False))
        use_observer = bool(getattr(cfg, "ripcord_observer", False))
        self.board = board = (
            Blackboard(history=self.history)
            if (self.history is not None or use_reflector or use_supervisor or use_observer)
            else None
        )
        reflector = None
        if use_reflector and board is not None:
            reflector = make_reflector(cfg, board, base_provider=provider)
            out(f"reflector: low-thinking {cfg.provider}")
        supervisor = None
        if use_supervisor and board is not None:
            supervisor = make_supervisor(cfg, board, base_provider=provider)
            out(f"supervisor: control agent (low-thinking {cfg.provider})")
        self.supervisor = supervisor
        front_app = make_front_app() if self.live else None
        ax_chain = None if sys.platform == "win32" else element_chain
        self.brain = Brain(
            provider=provider,
            decider=decider,
            ring=ring,
            executor=self.executor,
            gate=gate,
            clock=clock,
            telemetry=tele,
            tasks=self.tasks,
            killswitch=killswitch,
            printer=out,
            cursor=cursor_position,
            ax_chain=ax_chain,
            front_app=front_app,
            board=board,
            reflector=reflector,
            supervisor=supervisor,
            config=BrainConfig(
                max_turns=cfg.max_turns if cfg.max_turns > 0 else (24 if self.live else 12),
                max_seconds=cfg.max_seconds,
                max_tokens=cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                language=cfg.stt_language,
                dry_run=not self.live,
            ),
        )
        self.brain.hints.append(
            "Ripcord efficiency: finish in fewer turns. Combine independent commands in one reply; "
            "prefer `open \"AppName\"` to launch an installed app instead of Win-key search or clicking taskbar icons; "
            "for a website use `open \"https://...\"` directly instead of ctrl+l/type/return, and never open the "
            "same URL twice; click a video card's title text or thumbnail once (never big banner/carousel images or "
            "top ads), wait briefly, then click the player and press f for fullscreen; if an ad, popup, wrong page "
            "or new tab appears, recover first: press esc or ctrl+w to close it, or alt+left to go back, then look "
            "again; do not repeat the same click more than twice; avoid inspect unless the target is unreadable; "
            "keep waits <= 800 ms unless the app is clearly loading; if a step fails, try a different approach."
        )
        self._observer_stop = asyncio.Event()
        if board is not None and use_observer:
            pool = getattr(provider, "ripcord_pool", None)
            observer_provider = make_observer_provider(cfg, pool, base_provider=provider)
            self._observer_task = asyncio.create_task(
                observe_frames(
                    board,
                    ring,
                    observer_provider,
                    stop=self._observer_stop,
                    on_observation=lambda obs: self.bus.publish(
                        {"type": "observer", "app": obs.app, "summary": obs.summary}
                    ),
                    on_error=lambda exc: self.bus.publish({"type": "observer_error", "error": str(exc)[:200]}),
                )
            )
        if not self.no_tap:
            try:
                from ..act.interrupt import UserInputMonitor

                loop = asyncio.get_running_loop()
                # API/GUI sessions keep the Esc-x2 kill switch but do not pause on
                # every keyboard/mouse event: typing a task in the GUI should start
                # immediately. (CLI `run --live` keeps the user-takeover pause.)
                self.monitor = UserInputMonitor(
                    killswitch,
                    on_user_input=None,
                    on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
                ).start()
                self.brain.user_idle = self.monitor.idle_for
            except Exception as exc:  # noqa: BLE001
                if self.live:
                    raise RuntimeError(f"live mode needs the input monitor (Esc x2): {exc}") from exc
                out(f"warning: input monitor unavailable: {exc}")
        self.started = True
        self._started_at = time.time()
        self.bus.publish({"type": "status", **self.status()})

    # ------------------------------------------------------------------ tasks
    def status(self) -> dict:
        return {
            "started": self.started,
            "busy": self.busy,
            "dry_run": not self.live,
            "live": self.live,
            "provider": getattr(self.provider, "name", None),
            "model": getattr(self.cfg, "provider", None),
            "reasoning_effort": getattr(self.cfg, "reasoning_effort", "") or "default",
            "hedge": list(getattr(self.cfg, "hedge", []) or []),
            "observer": bool(getattr(self.cfg, "ripcord_observer", False)),
            "reflector": bool(getattr(self.cfg, "ripcord_reflector", False)),
            "supervisor": bool(getattr(self.cfg, "ripcord_supervisor", False)),
            "history": self._history_dir is not None,
            "history_dir": self._history_dir,
            "active_task_id": self._active_task_id,
            "queue": [{"id": str(item["id"]), "text": item["text"]} for item in self._queue],
            "queue_len": len(self._queue),
            "max_continuations": self.max_continuations,
            "last_result": dict(self.last_result) if self.last_result else None,
            "uptime_s": round(time.time() - self._started_at, 2) if self._started_at else 0.0,
            "events_subscribers": self.bus.subscribers,
            "log_tail": self.printer.lines[-20:] if self.printer is not None else [],
        }

    def board_dict(self) -> dict:
        if self.board is None:
            return {"enabled": False}
        snap = self.board.snapshot()
        return {
            "enabled": True,
            "version": snap.version,
            "task": snap.task,
            "frame": asdict(snap.frame) if snap.frame is not None else None,
            "observation": asdict(snap.observation) if snap.observation is not None else None,
            "intent": asdict(snap.intent) if snap.intent is not None else None,
            "actions": [asdict(a) for a in snap.actions],
            "reflection": asdict(snap.reflection) if snap.reflection is not None else None,
            "plan": asdict(snap.plan) if snap.plan is not None else None,
        }

    def history_events(self, *, kinds=None, last=None, text=None, limit=None) -> list[dict]:
        if self.history is None:
            return []
        events = self.history.recall(kinds=kinds, last=last, text=text, limit=limit)
        return [e.to_dict() for e in events]

    def submit_task(self, text: str) -> dict:
        """Start a task, or queue it behind the running one (deduplicated, FIFO)."""
        if not self.started or self.brain is None:
            raise RuntimeError("runtime is not started")
        text = (text or "").strip()
        if not text:
            raise ValueError("task text is empty")
        running = self.busy or (self._active_task is not None and not self._active_task.done())
        if running:
            for pos, item in enumerate(self._queue, start=1):
                if item["text"] == text:
                    return {"id": str(item["id"]), "text": text, "state": "queued", "position": pos, "duplicate": True}
            record = self.tasks.add(text, activate=False)
            self._queue.append({"id": record.id, "text": text, "queued_at": time.time()})
            position = len(self._queue)
            self.bus.publish({"type": "queued", "id": str(record.id), "text": text, "position": position})
            self.bus.publish({"type": "status", **self.status()})
            return {"id": str(record.id), "text": text, "state": "queued", "position": position}
        return self._start_task(text)

    def _start_task(self, text: str, task_id: int | None = None) -> dict:
        if task_id is None:
            record = self.tasks.add(text, activate=True)
            task_id = record.id
        else:
            self.tasks.activate(task_id)
        # Esc-x2 is sticky until the failing run ends; rearm it for each new
        # task so a previous stop does not kill every later task at turn 0.
        if self.killswitch is not None:
            self.killswitch.reset()
        self.brain.note_task_id = task_id
        self.busy = True
        self._active_task_id = str(task_id)
        self.last_result = None
        self.bus.publish({"type": "task", "id": str(task_id), "text": text})
        self._active_task = asyncio.create_task(self._run_task(text, task_id))
        self.bus.publish({"type": "status", **self.status()})
        return {"id": str(task_id), "text": text, "state": "working"}

    def _start_next(self) -> None:
        if self._closing or not self._queue:
            return
        item = self._queue.pop(0)
        if self.tasks.get(item["id"]) is None:
            return
        self._start_task(item["text"], task_id=item["id"])

    async def _run_task(self, text: str, task_id) -> None:
        from ..brain import RunResult

        result = None
        cancelled = False
        segment = 1
        total_turns = 0
        total_commands = 0
        max_segments = self.max_continuations + 1
        while True:
            if segment > 1:
                if result is None or result.status != "stuck":
                    self.brain.feedback.append(
                        "This is a continuation after the previous run hit its turn/time budget. Continue the same "
                        "task from the current screen; do not repeat steps that already succeeded."
                    )
            try:
                result = await self.brain.run(text, continue_task=(segment > 1))
            except asyncio.CancelledError:
                cancelled = True
                break
            except Exception as exc:  # noqa: BLE001
                result = RunResult("error", error=str(exc)[:300])
                break
            total_turns += result.turns
            total_commands += result.commands
            if (
                result.status in ("max_turns", "timeout", "stuck")
                and segment < max_segments
                and not self._closing
                and not cancelled
            ):
                reason = result.status
                if reason == "stuck":
                    # Freefall's anti-loop guard stopped on repeated identical
                    # actions. Continue in a fresh segment after resetting the
                    # repeat memory, with an explicit demand to change approach.
                    self.brain._prev_actions = []
                    self.brain._repeat_streak = 0
                    self.brain._prev_done = False
                    self.brain.feedback.append(
                        "The previous attempt was stopped because the same actions were repeated without any "
                        "visible screen change. Re-read the latest screenshot carefully, choose a visibly "
                        "different target or input method (double-click, keyboard shortcut, menu, or another "
                        "button), and do not repeat the skipped action."
                    )
                segment += 1
                if self.printer is not None:
                    self.printer.raw(
                        f"continuing task after {result.status} — segment {segment}/{max_segments}"
                    )
                self.bus.publish(
                    {
                        "type": "continuing",
                        "task_id": str(task_id),
                        "segment": segment,
                        "max_segments": max_segments,
                        "reason": result.status,
                    }
                )
                continue
            break
        if result is not None and not cancelled:
            result.turns = total_turns
            result.commands = total_commands
        if result is not None and result.status == "done":
            try:
                record = self.tasks.get(task_id)
                if record is not None and record.status != "done":
                    self.tasks.done(task_id)
            except Exception:  # noqa: BLE001
                pass
        self.busy = False
        self._active_task_id = None
        self._active_task = None
        payload = None
        if cancelled:
            payload = {
                "task_id": str(task_id),
                "status": "cancelled",
                "summary": "stopped by request",
                "finished_at": time.time(),
            }
        elif result is not None:
            payload = {
                "task_id": str(task_id),
                "status": result.status,
                "summary": result.summary,
                "error": result.error,
                "turns": result.turns,
                "commands": result.commands,
                "finished_at": time.time(),
            }
        if payload is not None:
            self.last_result = payload
            self.bus.publish({"type": "result", **payload})
        self._start_next()
        self.bus.publish({"type": "status", **self.status()})

    async def wait_task(self) -> None:
        """Wait until the active task and everything queued behind it has finished."""
        while True:
            task = self._active_task
            if task is None or task.done():
                if not self._queue:
                    return
            if task is not None and not task.done():
                await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0.01)

    async def stop(self, *, clear_queue: bool = True) -> dict:
        if clear_queue and self._queue:
            removed = list(self._queue)
            self._queue.clear()
            for item in removed:
                self.bus.publish({"type": "queue_clear", "id": str(item["id"])})
        task = self._active_task
        task_id = self._active_task_id
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._active_task is task:
                # The coroutine was cancelled before its first step, so its own
                # cleanup never ran: reset the runtime state here.
                self.busy = False
                self._active_task = None
                self._active_task_id = None
                self.bus.publish(
                    {"type": "result", "task_id": str(task_id), "status": "cancelled", "summary": "stopped by request"}
                )
                self._start_next()
        if clear_queue and self._queue:
            self._queue.clear()
        if not clear_queue and self._active_task is None:
            self._start_next()
        if self.executor is not None:
            self.executor.release_all()
        self.bus.publish({"type": "status", **self.status()})
        return self.status()

    async def close(self) -> None:
        if not self.started and self.brain is None:
            return
        self._closing = True
        await self.stop(clear_queue=True)
        if self._observer_task is not None:
            if self._observer_stop is not None:
                self._observer_stop.set()
            self._observer_task.cancel()
            await asyncio.gather(self._observer_task, return_exceptions=True)
            self._observer_task = None
        if self.monitor is not None:
            self.monitor.stop()
            self.monitor = None
        if self.executor is not None:
            self.executor.release_all()
        if self.capturer is not None:
            self.capturer.stop()
        if self.tele is not None:
            self.tele.close()
        if self.tasks is not None:
            self.tasks.close()
        try:
            from ..providers._http import aclose_all

            await aclose_all()
        except Exception:  # noqa: BLE001
            pass
        self.started = False
