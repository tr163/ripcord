"""OpenCode Go gateway: DeepSeek V4.1 Flash 1214 through an OpenAI-compatible API.

Spec `opencode-go:<model>`, e.g. `opencode-go:deepseek-v4.1-flash-fast`.
The Go subscription exposes Chat Completions at
https://opencode.ai/inference/go/openai/v1; frames travel as image_url parts.
"""

from __future__ import annotations

import os
import uuid
from typing import Sequence

from ..commands import NORM1000
from .base import Frame, Message, ProviderError
from .openai_compatible import OpenAICompatibleProvider

USER_AGENT = "ripcord/0.1"


class OpenCodeGoProvider(OpenAICompatibleProvider):
    vendor = "opencode-go"
    supports_response_format = True

    def __init__(self, model: str, api_key: str | None, base_url: str, reasoning_effort: str = ""):
        super().__init__(model, api_key, base_url)
        # Same reason as the DeepSeek adapter: on a 0-1000 grid the model lands
        # on the target instead of missing vertically on raw pixels.
        self.coordinate_space = NORM1000
        self.reasoning_effort = reasoning_effort.strip()
        # Go uses the session header for routing and prefix-cache reuse.
        self.session_id = (os.environ.get("RIPCORD_SESSION_ID") or "").strip() or uuid.uuid4().hex

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no OpenCode Go API key (set OPENCODE_API_KEY)")
        h = super().headers()
        h["user-agent"] = USER_AGENT
        h["x-opencode-session"] = self.session_id
        return h

    def _record_usage(self, usage: dict) -> None:
        super()._record_usage(usage)
        meta = usage.get("opencode") or {}
        if isinstance(meta, dict):
            allowance = meta.get("allowance")
            self.timing.allowance = float(allowance) if isinstance(allowance, (int, float)) else None
            source = meta.get("billing_source")
            self.timing.billing_source = str(source) if source is not None else None

    def payload(
        self, messages: list[Message], images: Sequence[Frame], max_tokens: int, response_format: dict | None = None
    ) -> dict:
        p = super().payload(messages, images, max_tokens)
        p.pop("thinking", None)
        if self.reasoning_effort:
            p["reasoning_effort"] = self.reasoning_effort
        else:
            # DeepSeek V4.1 Flash thinks at high effort by default, which delays
            # the first command line. `none` is the OpenAI-compatible spelling
            # the Go gateway accepts to turn it off.
            p["reasoning_effort"] = "none"
        if response_format is not None:
            p["response_format"] = response_format
        return p


def create(model: str, config) -> OpenCodeGoProvider:
    return OpenCodeGoProvider(
        model,
        config.api_key("opencode-go"),
        config.base_url("opencode-go"),
        reasoning_effort=getattr(config, "reasoning_effort", ""),
    )
