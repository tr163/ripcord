"""Supervisor: the control agent that watches the shared blackboard.

Responsibilities:
1. Orchestrate: decompose the goal into ordered concrete steps at task start.
2. Label: after each planner batch, review the board/screenshot/actions and tag
   every step as done / active / pending / blocked.
3. Guide: return one short instruction for the next planner turn (or confirm
   completion) so the actor cannot wander into repeated / conflicting actions.

It never executes actions itself. Output is strict JSON (response_format
json_object when the provider supports it). The plan is stored on the shared
board (`board.plan`) and rendered into every planner prompt.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from ..providers.base import Frame, Message
from .board import ActionRecord, Blackboard, Observation, Plan, Step, render_context

PLANNER_PROMPT = """You are the Supervisor (orchestrator) of a desktop agent.
Break the user's goal into 2-8 short, ordered, concrete, verifiable GUI steps for a Windows desktop.
Each step is one small outcome (open the app, create a project, choose X, enter Y, verify Z), not a vague phase.
Reply with ONE strict JSON object and nothing else:
{"steps": ["<step 1>", "<step 2>", "..."], "note": "<optional short note>"}"""

REVIEW_PROMPT = """You are the Supervisor (orchestrator) of a desktop agent. You watch the shared blackboard.
Your job: label every plan step as done / active / pending / blocked, keep exactly one active step, and tell the
fast actor the single next thing to do (or confirm the whole goal is complete).

Strict rules:
- Mark a step done ONLY if the actions or the screen observation prove it happened. Never trust a planner claim alone.
  Attempting an action (e.g. clicking a link) is NOT proof that the next page loaded or the video plays.
- If the latest actions failed, were refused, or repeated the same click/typing without visible progress, mark the
  current step blocked with a short reason and give a concretely different alternative (another button, keyboard
  shortcut, menu, or asking the user).
- If the screen shows an advertisement, popup, wrong page, wrong tab or unexpected state, do NOT keep clicking the same
  place: mark the current step blocked/active with the cause and make guidance a concrete recovery action (e.g.
  "press esc or ctrl+w to close the ad tab", "press alt+left to go back", "click the video title text, not the banner
  image", or "press ctrl+l and enter the official URL").
- Keep exactly one step active unless the task is complete. Never run ahead to later steps.
- guidance must be one short imperative sentence for the very next action. Empty string when complete.
Return ONE strict JSON object and nothing else:
{"steps": [{"id": 1, "status": "done|active|pending|blocked", "note": ""}],
 "current": <active step id or null>, "guidance": "<short next action>",
 "task_completed": <bool>, "note": "<short verdict reason>"}"""

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_JSON_OBJ = re.compile(r"\{.*\}", re.S)


def _extract_json(raw: str) -> dict[str, Any]:
    text = _FENCE.sub("", (raw or "").strip())
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = _JSON_OBJ.search(text)
        if not match:
            raise ValueError("supervisor reply has no JSON object") from None
        obj = json.loads(match.group(0))
    if not isinstance(obj, dict):
        raise ValueError("supervisor reply is not a JSON object")
    return obj


def parse_plan_json(raw: str, *, max_steps: int = 8) -> list[str]:
    obj = _extract_json(raw)
    items = obj.get("steps")
    if not isinstance(items, list):
        raise ValueError("plan JSON needs a 'steps' list")
    steps: list[str] = []
    for item in items:
        if isinstance(item, str):
            title = item.strip()
        elif isinstance(item, dict):
            title = str(item.get("title") or item.get("name") or item.get("text") or "").strip()
        else:
            title = ""
        if title:
            steps.append(title[:200])
        if len(steps) >= max_steps:
            break
    if not steps:
        raise ValueError("plan JSON has no usable steps")
    return steps


@dataclass(frozen=True)
class Supervision:
    statuses: dict[int, str]
    notes: dict[int, str]
    current: int | None
    guidance: str
    task_completed: bool
    note: str


def parse_supervision_json(raw: str, plan: Plan) -> Supervision:
    obj = _extract_json(raw)
    items = obj.get("steps")
    statuses: dict[int, str] = {s.id: s.status for s in plan.steps}
    notes: dict[int, str] = {s.id: s.note for s in plan.steps}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                sid = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if sid not in statuses:
                continue
            status = str(item.get("status", "")).strip().lower()
            if status in ("done", "active", "pending", "blocked"):
                statuses[sid] = status
            notes[sid] = str(item.get("note") or "")[:200]
    current = obj.get("current")
    if current is not None:
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = None
    if current not in statuses:
        active = [sid for sid, st in statuses.items() if st == "active"]
        current = active[0] if active else None
    guidance = str(obj.get("guidance") or "").strip()[:500]
    completed = bool(obj.get("task_completed", False))
    note = str(obj.get("note") or "")[:300]
    return Supervision(
        statuses=statuses,
        notes=notes,
        current=current,
        guidance=guidance,
        task_completed=completed,
        note=note,
    )


class Supervisor:
    """LLM-backed supervisor that owns the plan on the shared blackboard."""

    def __init__(self, provider, board: Blackboard | None = None, *, max_tokens: int = 500, clock=time.monotonic):
        self.provider = provider
        self.board = board
        self.max_tokens = max_tokens
        self._clock = clock

    async def _ask(self, prompt: str, images: list[Frame] | None = None) -> str:
        messages = [Message("user", prompt)]
        kwargs = (
            {"response_format": {"type": "json_object"}}
            if getattr(self.provider, "supports_response_format", False)
            else {}
        )
        chunks: list[str] = []
        async for chunk in self.provider.stream(messages, images=images or [], max_tokens=self.max_tokens, **kwargs):
            chunks.append(str(chunk))
        return "".join(chunks)

    async def plan(self, goal: str) -> Plan:
        """Decompose a new goal into ordered steps (reuse an existing matching plan)."""
        goal = goal.strip()
        if self.board is not None:
            existing = self.board.snapshot().plan
            if existing is not None and existing.goal == goal and existing.steps:
                return existing
        previous_rev = 0
        if self.board is not None and self.board.snapshot().plan is not None:
            previous_rev = self.board.snapshot().plan.revision
        try:
            raw = await self._ask(f"{PLANNER_PROMPT}\n\nGoal: {goal}")
            titles = parse_plan_json(raw)
            note = ""
        except Exception:  # noqa: BLE001 - a planning failure still leaves a usable one-step plan
            titles = [goal]
            note = "planner decomposition unavailable; single-step fallback"
        steps = tuple(
            Step(id=index + 1, title=title, status="active" if index == 0 else "pending")
            for index, title in enumerate(titles)
        )
        plan = Plan(
            t=self._clock(),
            goal=goal,
            steps=steps,
            current=steps[0].id if steps else None,
            revision=previous_rev + 1,
            note=note,
        )
        if self.board is not None:
            self.board.publish_plan(plan)
        return plan

    async def review(
        self,
        *,
        goal: str,
        turn: int,
        actions: list[ActionRecord] | tuple[ActionRecord, ...] = (),
        observation: Observation | None = None,
        frame: Frame | None = None,
    ) -> str | None:
        """Label plan steps after a batch and return guidance for the next planner turn."""
        if self.board is None:
            return None
        snapshot = self.board.snapshot()
        plan = snapshot.plan
        if plan is None:
            plan = await self.plan(goal)
        lines = [f"Goal: {goal}", f"Completed planner turn: {turn}", "Current plan:"]
        for step in plan.steps:
            note = f" ({step.note})" if step.note else ""
            lines.append(f"  [{step.status}] {step.id}. {step.title}{note}")
        if actions:
            lines.append("Actions in this batch:")
            for act in actions:
                status = "ok" if act.ok else "FAIL"
                detail = f" ({act.detail})" if act.detail else ""
                lines.append(f"- {act.line} -> {status}{detail}")
        else:
            lines.append("Actions in this batch: (none)")
        if observation is not None:
            lines.append(f"Screen observation: app={observation.app} summary={observation.summary}")
            if observation.changes:
                lines.append("Changes: " + "; ".join(observation.changes))
        board_text = render_context(snapshot)
        if board_text:
            lines.append("Shared blackboard:")
            lines.append(board_text)
        prompt = REVIEW_PROMPT + "\n\n" + "\n".join(lines)
        images = [frame] if frame is not None else []
        try:
            raw = await self._ask(prompt, images)
            verdict = parse_supervision_json(raw, plan)
        except Exception:  # noqa: BLE001 - never break the actor because the supervisor failed
            return None
        steps = tuple(
            Step(
                id=s.id,
                title=s.title,
                status=verdict.statuses.get(s.id, s.status),
                note=verdict.notes.get(s.id, s.note),
            )
            for s in plan.steps
        )
        new_plan = Plan(
            t=self._clock(),
            goal=plan.goal,
            steps=steps,
            current=verdict.current,
            revision=plan.revision + 1,
            note=verdict.note,
        )
        self.board.publish_plan(new_plan)
        guidance = verdict.guidance
        if verdict.task_completed:
            guidance = f"{guidance} All plan steps appear complete; verify with done." if guidance else (
                "All plan steps appear complete; verify with done."
            )
        return guidance or None
