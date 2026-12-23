"""Shared blackboard for Ripcord's concurrent desktop-agent loops.

Single event loop, no locks: writers update the board, readers call
`snapshot()` and get an immutable view with a monotonically increasing
version. All timestamps are monotonic seconds from the caller's clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .history import HistoryStore


@dataclass(frozen=True)
class FrameMark:
    """Reference to the latest screen frame kept by the capture ring."""

    seq: int
    t: float
    width: int = 0
    height: int = 0
    jpeg_size: int = 0


@dataclass(frozen=True)
class Observation:
    """What the Observer saw on one frame (read-only; never executes)."""

    t: float
    frame_seq: int | None = None
    app: str = ""
    summary: str = ""
    elements: tuple[dict[str, Any], ...] = ()
    changes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Intent:
    """Latest user intent: typed text or streaming voice transcript."""

    text: str = ""
    source: str = "text"
    final: bool = False
    revision: int = 0
    t: float = 0.0


@dataclass(frozen=True)
class ActionRecord:
    t: float
    line: str
    ok: bool = True
    detail: str = ""


@dataclass(frozen=True)
class Reflection:
    """Latest low-thinking post-action verdict from the Reflector."""

    t: float
    goal: str = ""
    step: int = 0
    task_completed: bool = False
    should_continue: bool = True
    next_action_plan: str = ""
    note: str = ""


@dataclass(frozen=True)
class BoardSnapshot:
    version: int
    task: str = ""
    frame: FrameMark | None = None
    observation: Observation | None = None
    intent: Intent | None = None
    actions: tuple[ActionRecord, ...] = field(default_factory=tuple)
    reflection: Reflection | None = None


class Blackboard:
    """Latest-wins shared state written by Listener, Observer and Planner."""

    def __init__(self, *, max_actions: int = 50, history: HistoryStore | None = None) -> None:
        self._version = 0
        self._task = ""
        self._frame: FrameMark | None = None
        self._observation: Observation | None = None
        self._intent: Intent | None = None
        self._actions: list[ActionRecord] = []
        self._reflection: Reflection | None = None
        self._max_actions = max(1, int(max_actions))
        self.history = history

    def _log(self, kind: str, *, t: float = 0.0, **data: Any) -> None:
        if self.history is not None:
            self.history.record(kind, t=t, **data)

    @property
    def version(self) -> int:
        return self._version

    def _bump(self) -> int:
        self._version += 1
        return self._version

    def set_task(self, task: str) -> int:
        self._task = task.strip()
        self._log("task", task=self._task)
        return self._bump()

    def publish_frame(self, mark: FrameMark) -> int:
        self._frame = mark
        self._log(
            "frame_mark",
            t=mark.t,
            seq=mark.seq,
            width=mark.width,
            height=mark.height,
            jpeg_size=mark.jpeg_size,
        )
        return self._bump()

    def archive_frame(self, frame) -> int:
        """Store the frame's JPEG in history (when attached) and publish its mark."""
        mark = FrameMark(
            seq=getattr(frame, "seq", 0),
            t=getattr(frame, "t", 0.0),
            width=getattr(frame, "width", 0),
            height=getattr(frame, "height", 0),
            jpeg_size=len(getattr(frame, "jpeg", b"")),
        )
        if self.history is not None:
            self.history.save_frame(frame, seq=mark.seq)
        self._frame = mark
        return self._bump()

    def publish_observation(self, obs: Observation) -> int:
        """Latest-wins by timestamp: a late answer for an older frame is dropped."""
        if self._observation is not None and obs.t < self._observation.t:
            return self._version
        self._observation = obs
        self._log(
            "observation",
            t=obs.t,
            frame_seq=obs.frame_seq,
            app=obs.app,
            summary=obs.summary,
            elements=list(obs.elements),
            changes=list(obs.changes),
        )
        return self._bump()

    def submit_intent(self, text: str, *, source: str = "text", final: bool = False, t: float = 0.0) -> Intent:
        revision = 1 if self._intent is None else self._intent.revision + 1
        self._intent = Intent(text=text.strip(), source=source, final=final, revision=revision, t=t)
        self._log("intent", t=t, text=text.strip(), source=source, final=final, revision=revision)
        self._bump()
        return self._intent

    def record_action(self, record: ActionRecord) -> int:
        self._actions.append(record)
        if len(self._actions) > self._max_actions:
            del self._actions[: len(self._actions) - self._max_actions]
        self._log("action", t=record.t, line=record.line, ok=record.ok, detail=record.detail)
        return self._bump()

    def publish_reflection(self, reflection: Reflection) -> int:
        self._reflection = reflection
        self._log(
            "reflection",
            t=reflection.t,
            goal=reflection.goal,
            step=reflection.step,
            task_completed=reflection.task_completed,
            should_continue=reflection.should_continue,
            next_action_plan=reflection.next_action_plan,
            note=reflection.note,
        )
        return self._bump()

    def snapshot(self) -> BoardSnapshot:
        return BoardSnapshot(
            version=self._version,
            task=self._task,
            frame=self._frame,
            observation=self._observation,
            intent=self._intent,
            actions=tuple(self._actions),
            reflection=self._reflection,
        )


def render_context(snapshot: BoardSnapshot, *, max_actions: int = 8) -> str:
    """Compact plain-text view of the board for a planner prompt."""
    lines: list[str] = []
    if snapshot.task:
        lines.append(f"[task] {snapshot.task}")
    if snapshot.intent is not None:
        kind = "final" if snapshot.intent.final else "partial"
        lines.append(f"[user:{snapshot.intent.source}:{kind}] {snapshot.intent.text}")
    obs = snapshot.observation
    if obs is not None:
        head = f"[observer] app={obs.app or '?'} summary={obs.summary or '(none)'}"
        lines.append(head)
        if obs.changes:
            lines.append("[screen changes] " + "; ".join(obs.changes))
        if obs.elements:
            parts = []
            for el in obs.elements:
                name = str(el.get("name", "")).strip()
                role = str(el.get("role", "")).strip()
                x, y = el.get("x"), el.get("y")
                label = f"{role} {name!r}" if role else repr(name)
                parts.append(f"{label}@({x},{y})" if x is not None and y is not None else label)
            lines.append("[elements] " + "; ".join(parts))
    if snapshot.actions:
        recent = snapshot.actions[-max_actions:]
        lines.append("[recent actions]")
        for act in recent:
            status = "ok" if act.ok else "FAIL"
            detail = f" ({act.detail})" if act.detail else ""
            lines.append(f"  {status} {act.line}{detail}")
    ref = snapshot.reflection
    if ref is not None:
        verdict = "done" if ref.task_completed else ("continue" if ref.should_continue else "stop")
        lines.append(f"[reflector] {verdict} step={ref.step}")
        if ref.next_action_plan:
            lines.append(f"  next: {ref.next_action_plan}")
        if ref.note:
            lines.append(f"  note: {ref.note}")
    return "\n".join(lines)
