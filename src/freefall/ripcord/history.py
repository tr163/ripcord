"""Persistent timestamped history and frame archive for Ripcord.

Inspired by MiniSkydive's `history.txt` + `frames/` archive: every board
update (task, frame, observation, intent, action, reflection) is appended to
`history.jsonl`; archived screen frames are saved as JPEG files under
`frames/`. Recall queries filter the in-memory log by kind, time range,
substring or tail count.

All writes are synchronous and small; the store is meant for single-event-loop
use. `ts` is wall-clock epoch seconds (for humans and range recalls), `t` is
the caller's session/monotonic time.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from ..types import Frame


@dataclass(frozen=True)
class HistoryEvent:
    ts: float
    t: float
    kind: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"ts": self.ts, "t": self.t, "kind": self.kind, "data": self.data}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> HistoryEvent:
        return cls(
            ts=float(raw.get("ts", 0.0)),
            t=float(raw.get("t", 0.0)),
            kind=str(raw.get("kind", "")),
            data=dict(raw.get("data") or {}),
        )

    @property
    def wall_time(self) -> str:
        return datetime.fromtimestamp(self.ts).strftime("%H:%M:%S")


class HistoryStore:
    """Append-only JSONL event log plus JPEG frame archive."""

    def __init__(self, directory, *, clock=time.time) -> None:
        self.dir = Path(directory)
        self.frames_dir = self.dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "history.jsonl"
        self._clock = clock
        self._events: list[HistoryEvent] = []
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    self._events.append(HistoryEvent.from_dict(json.loads(line)))
                except (ValueError, TypeError):
                    continue

    @property
    def events(self) -> tuple[HistoryEvent, ...]:
        return tuple(self._events)

    def record(self, kind: str, *, t: float = 0.0, **data) -> HistoryEvent:
        event = HistoryEvent(ts=float(self._clock()), t=float(t), kind=str(kind), data=dict(data))
        self._events.append(event)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
        return event

    def save_frame(self, frame, *, seq: int | None = None) -> str:
        """Write frame.jpeg to frames/frame-NNNNNN.jpg and record a frame event."""
        index = sum(1 for e in self._events if e.kind == "frame") + 1
        path = self.frames_dir / f"frame-{index:06d}.jpg"
        path.write_bytes(frame.jpeg)
        self.record(
            "frame",
            t=frame.t,
            seq=frame.seq if seq is None else seq,
            path=str(path),
            width=getattr(frame, "width", 0),
            height=getattr(frame, "height", 0),
            jpeg_size=len(frame.jpeg),
        )
        return str(path)

    def recall(
        self,
        *,
        kinds: Iterable[str] | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
        last: int | None = None,
        text: str | None = None,
        limit: int | None = None,
    ) -> list[HistoryEvent]:
        wanted = set(kinds) if kinds is not None else None
        needle = text.lower() if text else None
        out: list[HistoryEvent] = []
        for ev in self._events:
            if wanted is not None and ev.kind not in wanted:
                continue
            if since_ts is not None and ev.ts < since_ts:
                continue
            if until_ts is not None and ev.ts > until_ts:
                continue
            if needle is not None:
                hay = (ev.kind + " " + json.dumps(ev.data, ensure_ascii=False)).lower()
                if needle not in hay:
                    continue
            out.append(ev)
        if last is not None:
            out = out[-max(0, int(last)) :] if int(last) > 0 else []
        if limit is not None:
            out = out[: max(0, int(limit))]
        return out

    def recall_text(self, **query) -> str:
        """Compact human/model-readable text for matching events."""
        return format_events(self.recall(**query))

    def recall_with_frames(self, *, max_frames: int = 2, **query) -> tuple[list[HistoryEvent], list[Frame]]:
        """Recall events plus up to `max_frames` archived screenshots near them.

        Frame events matching the query are preferred; otherwise the latest
        archived frames at or before the most recent matched event are used.
        """
        events = self.recall(**query)
        frame_events = [e for e in events if e.kind == "frame"]
        if not frame_events:
            anchor = events[-1].ts if events else None
            frame_events = [e for e in self._events if e.kind == "frame" and (anchor is None or e.ts <= anchor)]
            if not frame_events:
                frame_events = [e for e in self._events if e.kind == "frame"]
        frames: list[Frame] = []
        for ev in frame_events[-max(0, int(max_frames)) :] if max_frames > 0 else []:
            path = Path(str(ev.data.get("path", "")))
            try:
                jpeg = path.read_bytes()
            except OSError:
                continue
            frames.append(
                Frame(
                    jpeg,
                    int(ev.data.get("width", 0)),
                    int(ev.data.get("height", 0)),
                    float(ev.t),
                    seq=int(ev.data.get("seq", 0)),
                    meta={"history": True, "path": str(path), "ts": ev.ts},
                )
            )
        return events, frames


def format_events(events: Iterable[HistoryEvent]) -> str:
    return "\n".join(f"[{ev.wall_time}] {ev.kind}: {_summarize(ev)}" for ev in events)


def _summarize(ev: HistoryEvent) -> str:
    d = ev.data
    if ev.kind == "frame":
        return f"seq={d.get('seq')} {d.get('width')}x{d.get('height')} saved={d.get('path')}"
    if ev.kind == "action":
        status = "ok" if d.get("ok", True) else "FAIL"
        detail = f" ({d.get('detail')})" if d.get("detail") else ""
        return f"{d.get('line', '')} -> {status}{detail}"
    if ev.kind == "observation":
        return f"app={d.get('app', '')} summary={d.get('summary', '')}"
    if ev.kind == "intent":
        final = "final" if d.get("final") else "partial"
        return f"{d.get('source', '')}:{final} {d.get('text', '')}"
    if ev.kind == "reflection":
        verdict = "done" if d.get("task_completed") else ("continue" if d.get("should_continue") else "stop")
        return f"{verdict} step={d.get('step', '')} next={d.get('next_action_plan', '')}"
    if ev.kind == "task":
        return str(d.get("task", ""))
    return json.dumps(d, ensure_ascii=False)[:300]
