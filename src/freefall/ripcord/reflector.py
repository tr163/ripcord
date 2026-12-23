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
- Never emit command lines; the fast actor does the clicking."""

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

    def __init__(self, provider, board: Blackboard | None = None, *, max_tokens: int = 300, clock=time.monotonic):
        self.provider = provider
        self.board = board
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
        lines.append("Return the strict JSON verdict now.")
        return "\n".join(lines)

    async def evaluate(
        self,
        *,
        goal: str,
        step: int,
        actions: list[ActionRecord] | tuple[ActionRecord, ...] = (),
        observation: Observation | None = None,
        frame: Frame | None = None,
    ) -> ReflectionDecision:
        messages = [
            Message("system", REFLECTOR_PROMPT),
            Message("user", self._prompt(goal=goal, step=step, actions=actions, observation=observation)),
        ]
        images = [frame] if frame is not None else []
        chunks: list[str] = []
        kwargs = (
            {"response_format": {"type": "json_object"}}
            if getattr(self.provider, "supports_response_format", False)
            else {}
        )
        async for chunk in self.provider.stream(messages, images=images, max_tokens=self.max_tokens, **kwargs):
            chunks.append(str(chunk))
        now = self._clock()
        raw = "".join(chunks)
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
