"""HedgedProvider: race several providers on one planner turn.

Only the first stream that produces a complete line accepted by `accept` wins.
Losers are cancelled and closed; their chunks are never yielded, so a losing
plan can never reach the command parser or the executor.
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable, Sequence

from ..providers.base import Frame, Message, ProviderError, ToolSpec


class HedgedProvider:
    """Provider-compatible wrapper over N racing providers with one winner."""

    def __init__(self, providers: Sequence[Any], *, accept: Callable[[str], bool] | None = None) -> None:
        if not providers:
            raise ValueError("HedgedProvider needs at least one provider")
        spaces = {getattr(p, "coordinate_space", None) for p in providers}
        if len(spaces) > 1:
            raise ValueError(f"hedged providers disagree on coordinate_space: {sorted(map(str, spaces))}")
        self.providers = list(providers)
        self.accept = accept
        self.name = "hedge(" + " | ".join(str(getattr(p, "name", type(p).__name__)) for p in self.providers) + ")"
        self._winner: Any = None

    @property
    def timing(self):
        return getattr(self._winner or self.providers[0], "timing", None)

    @property
    def coordinate_space(self):
        return getattr(self.providers[0], "coordinate_space", None)

    @property
    def supports_images(self) -> bool:
        return all(getattr(p, "supports_images", False) for p in self.providers)

    @property
    def supports_audio_in(self) -> bool:
        return all(getattr(p, "supports_audio_in", False) for p in self.providers)

    def __getattr__(self, name):
        # Attributes not owned by the racer (e.g. vendor flags) come from the primary.
        return getattr(self.providers[0], name)

    def _make_accept(self, images: Sequence[Frame]) -> Callable[[str], bool]:
        """Explicit accept wins; otherwise a line must be a valid command."""
        if self.accept is not None:
            return self.accept
        from ..commands import Command, NORM1000, parse_line

        if self.coordinate_space == NORM1000:
            width = height = 1001
        else:
            width = getattr(images[-1], "width", None) if images else None
            height = getattr(images[-1], "height", None) if images else None

        def acceptable(line: str) -> bool:
            text = line.strip()
            if not text:
                return False
            return isinstance(parse_line(text, width=width, height=height), Command)

        return acceptable

    def _accepted(self, text: str, *, finished: bool, accept: Callable[[str], bool]) -> bool:
        lines = text.split("\n")
        complete = lines[:-1]
        if finished and lines[-1].strip():
            complete = [*complete, lines[-1]]
        return any(accept(line) for line in complete)

    async def _pump(self, idx: int, provider, messages, images, tools, max_tokens, q: asyncio.Queue) -> None:
        stream = provider.stream(messages, images=images, tools=tools, max_tokens=max_tokens)
        try:
            async for chunk in stream:
                q.put_nowait((idx, "chunk", chunk))
            q.put_nowait((idx, "done", None))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - delivered to the racer, re-raised if it matters
            q.put_nowait((idx, "error", exc))
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 - closing a cancelled stream must not mask the result
                    pass

    async def stream(
        self,
        messages: Sequence[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[Any]:
        q: asyncio.Queue = asyncio.Queue()
        accept = self._make_accept(images)
        tasks = [
            asyncio.create_task(self._pump(i, p, messages, images, tools, max_tokens, q))
            for i, p in enumerate(self.providers)
        ]
        n = len(tasks)
        buffers: dict[int, str] = {i: "" for i in range(n)}
        raw: dict[int, list[Any]] = {i: [] for i in range(n)}
        finished: set[int] = set()
        errors: dict[int, BaseException] = {}
        winner: int | None = None
        winner_finished = False
        try:
            while winner is None:
                if len(finished) == n:
                    if errors:
                        raise errors[max(errors)]
                    raise ProviderError("all hedged providers finished without a usable line")
                idx, kind, payload = await q.get()
                if kind == "chunk":
                    raw[idx].append(payload)
                    buffers[idx] += str(payload)
                    if self._accepted(buffers[idx], finished=False, accept=accept):
                        winner = idx
                elif kind == "done":
                    finished.add(idx)
                    if self._accepted(buffers[idx], finished=True, accept=accept):
                        winner = idx
                        winner_finished = True
                else:
                    finished.add(idx)
                    errors[idx] = payload
            self._winner = self.providers[winner]
            for i, task in enumerate(tasks):
                if i != winner:
                    task.cancel()
            for chunk in raw[winner]:
                yield chunk
            if winner_finished:
                return
            while True:
                idx, kind, payload = await q.get()
                if idx != winner:
                    continue
                if kind == "chunk":
                    yield payload
                elif kind == "done":
                    break
                else:
                    raise payload
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
