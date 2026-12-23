import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.providers import _http, get_provider
from freefall.providers.base import Message, ProviderError
from freefall.types import Frame

FRAME = Frame(b"jpg", 4, 2, 0.0)
MSGS = [Message("system", "sys"), Message("user", "do it")]


def sse(events):
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


@pytest.fixture
def mock(monkeypatch):
    seen = []

    def install(handler):
        def wrapped(request):
            seen.append(request)
            return handler(request)

        c = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
        monkeypatch.setattr(_http, "client", lambda base_url="": c)
        return seen

    return install


def collect(provider, images=(FRAME,), **kw):
    async def go():
        return [c async for c in provider.stream(MSGS, images=images, max_tokens=50, **kw)]

    return asyncio.run(go())


def test_opencode_go_streams_text_and_hides_reasoning(mock, monkeypatch):
    seen = mock(
        lambda r: sse(
            [
                {"choices": [{"delta": {"role": "assistant", "content": None, "reasoning_content": "hidden"}}]},
                {"choices": [{"delta": {"content": "click 1 2\n"}}]},
                {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}},
            ]
        )
    )
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    monkeypatch.delenv("RIPCORD_SESSION_ID", raising=False)
    p = get_provider("opencode-go:deepseek-v4.1-flash-fast", Config())
    assert p.name == "opencode-go:deepseek-v4.1-flash-fast"
    assert collect(p) == ["click 1 2\n"]
    req = seen[0]
    assert str(req.url) == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer k"
    assert req.headers["user-agent"] == "ripcord/0.1"
    assert req.headers["x-opencode-session"] == p.session_id
    body = json.loads(req.content)
    assert body["model"] == "deepseek-v4.1-flash-fast"
    assert body["stream"] is True
    assert body["reasoning_effort"] == "low"  # Ripcord default thinking strength
    assert body["messages"][-1]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert (p.timing.input_tokens, p.timing.output_tokens) == (7, 2)


def test_opencode_go_session_header_is_stable_and_overridable(mock, monkeypatch):
    mock(lambda r: sse([{"choices": [{"delta": {"content": "done\n"}}]}]))
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    monkeypatch.setenv("RIPCORD_SESSION_ID", "ripcord-fixed")
    p = get_provider("opencode-go:deepseek-v4.1-flash-fast", Config())
    collect(p, images=())
    collect(p, images=())
    assert p.session_id == "ripcord-fixed"


def test_opencode_go_reasoning_effort_override(mock, monkeypatch):
    seen = mock(
        lambda r: sse(
            [
                {"choices": [{"delta": {"content": "done\n"}}]},
                {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
            ]
        )
    )
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    cfg = Config(reasoning_effort="low")
    p = get_provider("opencode-go:deepseek-v4.1-flash-fast", cfg)
    collect(p, images=())
    body = json.loads(seen[0].content)
    assert body["reasoning_effort"] == "low"
    assert "thinking" not in body
    # explicit "none" turns thinking off for the fastest possible first line
    p_off = get_provider("opencode-go:deepseek-v4.1-flash-fast", Config(reasoning_effort="none"))
    collect(p_off, images=())
    assert json.loads(seen[1].content)["reasoning_effort"] == "none"


def test_opencode_go_needs_its_key(mock, monkeypatch):
    seen = mock(lambda r: sse([]))
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    with pytest.raises(ProviderError, match="OPENCODE_API_KEY"):
        collect(get_provider("opencode-go:deepseek-v4.1-flash-fast", Config()))
    assert seen == []


def test_opencode_go_response_format_passthrough(mock, monkeypatch):
    seen = mock(
        lambda r: sse(
            [
                {"choices": [{"delta": {"content": '{"ok": true}'}}]},
                {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                                           "opencode": {"billing_source": "go", "allowance": 0.5}}},
            ]
        )
    )
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    p = get_provider("opencode-go:deepseek-v4.1-flash-fast", Config())
    assert collect(p, images=(), response_format={"type": "json_object"}) == ['{"ok": true}']
    body = json.loads(seen[0].content)
    assert body["response_format"] == {"type": "json_object"}
    assert p.timing.billing_source == "go" and p.timing.allowance == 0.5


def test_opencode_go_coordinate_space(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    p = get_provider("opencode-go:deepseek-v4.1-flash-fast", Config())
    assert p.coordinate_space == "norm1000"
