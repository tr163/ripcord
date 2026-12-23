"""Observer: read-only screen-to-JSON worker that feeds the WorldBoard.

It never emits commands. The planner sees its Observation as compact text in
the prompt and keeps its own eyes on the latest frame.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable

from ..providers.base import Frame, Message, ProviderError
from .board import Blackboard, Observation

OBSERVER_PROMPT = """You are the Observer of a desktop agent.
Look at the screenshot and reply with ONE JSON object and nothing else:
{"app": "<active app or window title>", "summary": "<one short sentence>",
 "elements": [{"name": "<visible label>", "role": "<button|field|link|text|...>",
               "x": <0-1000>, "y": <0-1000>}],
 "changes": ["<what changed since the previous observation>"]}
Coordinates use a 0-1000 grid over the screenshot. List at most 12 actionable
elements. Never give instructions or commands."""

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def parse_observation(text: str, *, t: float, frame_seq: int | None) -> Observation:
    """Parse the Observer's reply; raise ValueError on malformed JSON."""
    cleaned = _FENCE.sub("", text.strip())
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("observer reply has no JSON object")
    raw = json.loads(cleaned[start : end + 1])
    if not isinstance(raw, dict):
        raise ValueError("observer reply is not a JSON object")
    elements: list[dict[str, Any]] = []
    for item in raw.get("elements") or []:
        if not isinstance(item, dict):
            continue
        el: dict[str, Any] = {
            "name": str(item.get("name", ""))[:80],
            "role": str(item.get("role", ""))[:30],
        }
        for key in ("x", "y"):
            val = item.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                el[key] = max(0, min(1000, int(round(val))))
        elements.append(el)
    changes = tuple(str(c)[:200] for c in (raw.get("changes") or []) if isinstance(c, str))[:8]
    return Observation(
        t=t,
        frame_seq=frame_seq,
        app=str(raw.get("app", ""))[:120],
        summary=str(raw.get("summary", ""))[:300],
        elements=tuple(elements[:12]),
        changes=changes,
    )


class WorldObserver:
    """Runs one low-effort model call per changed frame and writes the board."""

    def __init__(self, provider, board: Blackboard, *, max_tokens: int = 320) -> None:
        self.provider = provider
        self.board = board
        self.max_tokens = max_tokens

    async def observe(self, frame: Frame, *, seq: int | None = None, t: float | None = None) -> Observation:
        messages = [Message("system", OBSERVER_PROMPT), Message("user", "Observe the current screen.")]
        chunks: list[str] = []
        async for chunk in self.provider.stream(messages, images=[frame], max_tokens=self.max_tokens):
            chunks.append(str(chunk))
        text = "".join(chunks)
        if not text.strip():
            raise ProviderError("observer returned no text")
        obs = parse_observation(text, t=frame.t if t is None else t, frame_seq=seq)
        self.board.publish_observation(obs)
        return obs


async def observe_frames(
    board: Blackboard,
    ring,
    provider,
    *,
    stop: asyncio.Event | None = None,
    on_observation: Callable[[Observation], None] | None = None,
    on_error: Callable[[BaseException], None] | None = None,
    poll_s: float = 0.1,
    min_interval_s: float = 0.0,
) -> None:
    """Background loop: observe each newly captured frame and write the board.

    One Observer call runs at a time (latest-wins); a slow frame is skipped
    rather than queued. Errors are reported through `on_error` and do not stop
    the loop.
    """
    worker = WorldObserver(provider, board)
    seen = -1
    while not (stop is not None and stop.is_set()):
        frame = ring.newest()
        if frame is None or frame.seq == seen:
            await asyncio.sleep(poll_s)
            continue
        seen = frame.seq
        try:
            obs = await worker.observe(frame, seq=frame.seq)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - observer failures must not kill the planner
            if on_error is not None:
                on_error(exc)
            if min_interval_s:
                await asyncio.sleep(min_interval_s)
            continue
        if on_observation is not None:
            on_observation(obs)
        if min_interval_s:
            await asyncio.sleep(min_interval_s)
