"""Listener: deterministic turn-taking for typed and streaming-voice input.

No model call here. Voice partials may start a turn before the speaker has
finished; while the planner has not emitted a command yet, a newer partial
can cancel and replace that turn (coalesced so we do not restart on every
character). Once commands are being emitted, partials queue for the next turn
and a final transcript (or typed Enter) preempts.
"""

from __future__ import annotations

from dataclasses import dataclass

START = "start"
RESTART = "restart"
QUEUE = "queue"


@dataclass(frozen=True)
class Decision:
    kind: str  # "start" | "restart" | "queue"
    text: str
    reason: str
    revision: int = 0


class Listener:
    """Tracks one active planner turn and decides what new input should do."""

    def __init__(self, *, coalesce_s: float = 0.25) -> None:
        self.coalesce_s = max(0.0, float(coalesce_s))
        self._active = False
        self._emitted = False
        self._submitted = ""
        self._last_start_t = float("-inf")
        self._pending: tuple[str, int, str] | None = None  # text, revision, reason

    @property
    def active(self) -> bool:
        return self._active

    @property
    def emitted(self) -> bool:
        return self._emitted

    @property
    def pending(self) -> bool:
        return self._pending is not None

    def begin_turn(self, text: str, now: float) -> None:
        """The runtime actually sent `text` to the planner at time `now`."""
        self._active = True
        self._emitted = False
        self._submitted = text.strip()
        self._last_start_t = now
        self._pending = None

    def end_turn(self) -> None:
        """The planner turn finished (yield/idle/done)."""
        self._active = False
        self._emitted = False
        self._pending = None

    def mark_emitted(self) -> None:
        """The current turn has produced its first command line."""
        self._emitted = True

    def text_submit(self, text: str, now: float) -> Decision | None:
        """Typed input (Enter): always preempts an active turn."""
        text = text.strip()
        if not text:
            return None
        self._pending = None
        return Decision(RESTART if self._active else START, text, "typed input")

    def voice_partial(self, text: str, now: float, revision: int = 0) -> Decision | None:
        text = text.strip()
        if not text:
            return None
        if not self._active:
            return Decision(START, text, "voice partial started turn", revision)
        if self._emitted:
            return Decision(QUEUE, text, "voice partial while acting", revision)
        if self.coalesce_s and now - self._last_start_t < self.coalesce_s:
            self._pending = (text, revision, "voice partial before first command")
            return None
        return Decision(RESTART, text, "voice partial before first command", revision)

    def voice_final(self, text: str, now: float, revision: int = 0) -> Decision | None:
        text = text.strip()
        if not text:
            return None
        self._pending = None
        if not self._active:
            return Decision(START, text, "voice final started turn", revision)
        if not self._emitted or text != self._submitted:
            return Decision(RESTART, text, "voice final", revision)
        return Decision(QUEUE, text, "voice final unchanged", revision)

    def flush(self, now: float) -> Decision | None:
        """Return a pending coalesced partial once its window has elapsed."""
        if self._pending is None:
            return None
        if self._active and self._emitted:
            self._pending = None
            return None
        if now - self._last_start_t < self.coalesce_s and self._active:
            return None
        text, revision, reason = self._pending
        self._pending = None
        if not self._active:
            return Decision(START, text, reason, revision)
        return Decision(RESTART, text, reason, revision)
