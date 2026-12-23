"""OpenCode Go usage/allowance readout for the current API key."""

from __future__ import annotations

from typing import Any

from ..providers import _http
from ..providers.base import ProviderError

USER_AGENT = "ripcord/0.1"
LIMITS = ("rolling", "weekly", "monthly")


def usage_url(base_url: str) -> str:
    """Derive the Go usage endpoint from the Chat Completions base URL."""
    base = base_url.rstrip("/")
    for suffix in ("/openai/v1", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return f"{base}/v1/usage"


async def fetch_usage(cfg, *, client=None) -> dict[str, Any]:
    key = cfg.api_key("opencode-go")
    if not key:
        raise ProviderError("no OpenCode Go API key (set OPENCODE_API_KEY)")
    url = usage_url(cfg.base_url("opencode-go"))
    c = client or _http.client(url)
    try:
        response = await c.get(url, headers={"authorization": f"Bearer {key}", "user-agent": USER_AGENT})
    except Exception as exc:  # noqa: BLE001 - surface a short, scrubbed error to the CLI
        raise ProviderError(f"usage request failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise ProviderError(f"usage request failed: HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise ProviderError("usage response was not JSON") from None
    usage = data.get("usage", data) if isinstance(data, dict) else data
    if not isinstance(usage, dict):
        raise ProviderError("usage response had no usage object")
    return usage


def format_usage(usage: dict[str, Any]) -> str:
    lines = ["OpenCode Go usage:"]
    for name in LIMITS:
        item = usage.get(name)
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "?"))
        percent = item.get("percent")
        resets = item.get("resetsAt", "")
        lines.append(f"  {name:<8} {status:<12} {percent}%  resets {resets}")
    if len(lines) == 1:
        lines.append("  (no rolling/weekly/monthly limits in the response)")
    return "\n".join(lines)
