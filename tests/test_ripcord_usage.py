import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.providers.base import ProviderError
from freefall.ripcord.usage import fetch_usage, format_usage, usage_url


def test_usage_url_derivation():
    assert usage_url("https://opencode.ai/inference/go/openai/v1") == "https://opencode.ai/inference/go/v1/usage"
    assert usage_url("https://opencode.ai/inference/go/v1/") == "https://opencode.ai/inference/go/v1/usage"
    assert usage_url("https://example.test/go") == "https://example.test/go/v1/usage"


def test_fetch_usage_parses_response(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["ua"] = request.headers.get("user-agent")
        return httpx.Response(
            200,
            json={
                "usage": {
                    "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-12-23T20:00:00Z"},
                    "weekly": {"status": "ok", "percent": 10, "resetsAt": "2026-12-28T00:00:00Z"},
                    "monthly": {"status": "rate-limited", "percent": 100, "resetsAt": "2027-01-01T00:00:00Z"},
                }
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    usage = asyncio.run(fetch_usage(Config(), client=client))
    assert seen == {
        "url": "https://opencode.ai/inference/go/v1/usage",
        "auth": "Bearer k",
        "ua": "ripcord/0.1",
    }
    assert usage["rolling"]["percent"] == 30
    text = format_usage(usage)
    assert "rolling  ok           30%" in text
    assert "monthly  rate-limited 100%" in text


def test_fetch_usage_needs_key(monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    with pytest.raises(ProviderError, match="OPENCODE_API_KEY"):
        asyncio.run(fetch_usage(Config()))


def test_fetch_usage_http_error(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"error": "no"})))
    with pytest.raises(ProviderError, match="HTTP 401"):
        asyncio.run(fetch_usage(Config(), client=client))
