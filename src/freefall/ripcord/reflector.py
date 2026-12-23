"""Post-action low-thinking Reflector (inspired by MiniSkydive's dual-mode loop).

The fast planner emits command lines with thinking off; after a batch of
actions a second, low-thinking call looks at the goal, what ran, the shared
blackboard and the latest screenshot and returns strict JSON:
`task_completed`, `should_continue`, `next_action_plan`. It never emits
commands itself.

MiniSkydive (MiG-NJU/MiniSkydive, Apache-2.0) uses the same fast-action +
low-thinking JSON reflection split; this is an independent implementation
for Ripcord's blackboard and Go provider.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from ..providers.base import Frame, Message
from .board import ActionRecord, Blackboard, Observation, Reflection, render_context
from .history import HistoryStore, format_events

_RECALL = re.compile(r"^\s*recall_history\s*(.*?)\s*$", re.I)
_HISTORY_KINDS = {"task", "frame", "frame_mark", "observation", "intent", "action", "reflection"}


def parse_recall_directive(plan: str) -> dict | None:
    """Parse `recall_history` / `last N` / `<kind>` / `<substring>` from a plan."""
    match = _RECALL.match(plan or "")
    if not match:
        return None
    tail = match.group(1).strip()
    if not tail:
        return {}
    low = tail.lower()
    if low.startswith("last "):
        try:
            return {"last": max(1, int(tail.split()[1]))}
        except (IndexError, ValueError):
            return {}
    if low in _HISTORY_KINDS:
        return {"kinds": [low]}
    return {"text": tail}

REFLECTOR_PROMPT = """You are the post-action verifier and planner of a desktop agent.
The fast actor has no chain-of-thought; you think briefly and verify strictly.
Use the goal, the executed actions, the shared blackboard and (when present) the latest screenshot.
Return ONE strict JSON object and nothing else:
{"task_completed": <bool>, "should_continue": <bool>,
 "next_action_plan": "<short ordered plan>", "note": "<short reason>"}
Rules:
- task_completed=true only when the ENTIRE goal is visibly achieved on the latest screen.
- should_continue=false when the goal is complete or you are blocked waiting for the user.
- next_action_plan is empty when done, otherwise the concrete immediate next step(s).
- Never emit command lines; the fast actor does the clicking.
- If a history archive is available and you need earlier events/screens, set next_action_plan to exactly
  `recall_history last N`, `recall_history <kind>` or `recall_history <text>` and wait for the recalled history."""

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_JSON_OBJ = re.compile(r"\{.*\}", re.S)


@dataclass(frozen=True)
class ReflectionDecision:
    task_completed: bool
    should_continue: bool
    next_action_plan: str = ""
    note: str = ""
    t: float = 0.0


def parse_reflection_json(raw: str, *, t: float = 0.0) -> ReflectionDecision:
    """Parse the Reflector's reply; accept fences/prose around one JSON object."""
    text = _FENCE.sub("", raw.strip())
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = _JSON_OBJ.search(text)
        if not match:
            raise ValueError("reflection reply has no JSON object") from None
        obj = json.loads(match.group(0))
    if not isinstance(obj, dict):
        raise ValueError("reflection reply is not a JSON object")
    if "need_continue" in obj and "should_continue" not in obj:
        obj["should_continue"] = obj.pop("need_continue")
    if "next_step" in obj and "next_action_plan" not in obj:
        obj["next_action_plan"] = obj.pop("next_step")
    completed = obj.get("task_completed")
    cont = obj.get("should_continue")
    if not isinstance(completed, bool) or not isinstance(cont, bool):
        raise ValueError("reflection JSON needs boolean task_completed and should_continue")
    return ReflectionDecision(
        task_completed=completed,
        should_continue=cont,
        next_action_plan=str(obj.get("next_action_plan") or "")[:2000],
        note=str(obj.get("note") or obj.get("reason") or "")[:500],
        t=t,
    )


class PostActionReflector:
    """One low-thinking JSON call per batch; writes the verdict to the board."""

    def __init__(
        self,
        provider,
        board: Blackboard | None = None,
        *,
        history: HistoryStore | None = None,
        max_recall_rounds: int = 2,
        max_recall_frames: int = 2,
        max_tokens: int = 300,
        clock=time.monotonic,
    ):
        self.provider = provider
        self.board = board
        self.history = history if history is not None else (board.history if board is not None else None)
        self.max_recall_rounds = max(0, int(max_recall_rounds))
        self.max_recall_frames = max(0, int(max_recall_frames))
        self.max_tokens = max_tokens
        self._clock = clock

    def _prompt(
        self,
        *,
        goal: str,
        step: int,
        actions: list[ActionRecord] | tuple[ActionRecord, ...],
        observation: Observation | None,
    ) -> str:
        lines = [f"Goal: {goal}", f"Completed step: {step}"]
        if actions:
            lines.append("Actions executed:")
            for act in actions:
                status = "ok" if act.ok else "FAIL"
                detail = f" ({act.detail})" if act.detail else ""
                lines.append(f"- {act.line} -> {status}{detail}")
        else:
            lines.append("Actions executed: (none)")
        if observation is not None:
            lines.append(f"Screen observation: app={observation.app} summary={observation.summary}")
            if observation.changes:
                lines.append("Changes: " + "; ".join(observation.changes))
        if self.board is not None:
            board_text = render_context(self.board.snapshot())
            if board_text:
                lines.append("Shared blackboard:")
                lines.append(board_text)
        if self.history is not None:
            lines.append(
                "History archive is available: set next_action_plan to `recall_history last N`, "
                "`recall_history <kind>` or `recall_history <text>` to inspect it."
            )
        lines.append("Return the strict JSON verdict now.")
        return "\n".join(lines)

    async def _ask(self, prompt: str, images: list[Frame]) -> tuple[str, float]:
        messages = [Message("system", REFLECTOR_PROMPT), Message("user", prompt)]
        chunks: list[str] = []
        kwargs = (
            {"response_format": {"type": "json_object"}}
            if getattr(self.provider, "supports_response_format", False)
            else {}
        )
        async for chunk in self.provider.stream(messages, images=images, max_tokens=self.max_tokens, **kwargs):
            chunks.append(str(chunk))
        return "".join(chunks), self._clock()

    async def evaluate(
        self,
        *,
        goal: str,
        step: int,
        actions: list[ActionRecord] | tuple[ActionRecord, ...] = (),
        observation: Observation | None = None,
        frame: Frame | None = None,
    ) -> ReflectionDecision:
        prompt = self._prompt(goal=goal, step=step, actions=actions, observation=observation)
        current_images = [frame] if frame is not None else []
        images = list(current_images)
        raw, now = await self._ask(prompt, images)
        rounds = 0
        while self.history is not None and rounds < self.max_recall_rounds:
            try:
                parsed = parse_reflection_json(raw, t=now)
            except ValueError:
                break
            query = parse_recall_directive(parsed.next_action_plan)
            if query is None:
                break
            events, recalled_frames = self.history.recall_with_frames(
                max_frames=self.max_recall_frames, **query
            )
            recalled = format_events(events)[-4000:] or "(no matching history events)"
            if recalled_frames:
                images = [*recalled_frames, *current_images]
                frame_note = (
                    f"\n{len(recalled_frames)} recalled historical screenshot(s) are attached as the first image(s)"
                    + ("; the last image is the current screen." if current_images else ".")
                )
            else:
                images = list(current_images)
                frame_note = ""
            prompt = (
                f"{prompt}\n\n[RECALLED HISTORY for {parsed.next_action_plan!r}]\n{recalled}{frame_note}\n"
                "Use the recalled history above, then either request another `recall_history ...` or return "
                "the strict JSON verdict now."
            )
            raw, now = await self._ask(prompt, images)
            rounds += 1
        try:
            decision = parse_reflection_json(raw, t=now)
        except ValueError as exc:
            decision = ReflectionDecision(
                task_completed=False,
                should_continue=True,
                next_action_plan="Inspect the latest live screenshot directly and take the immediate next step.",
                note=f"invalid reflection JSON: {exc}",
                t=now,
            )
        if self.board is not None:
            self.board.publish_reflection(
                Reflection(
                    t=now,
                    goal=goal,
                    step=step,
                    task_completed=decision.task_completed,
                    should_continue=decision.should_continue,
                    next_action_plan=decision.next_action_plan,
                    note=decision.note,
                )
            )
        return decision
