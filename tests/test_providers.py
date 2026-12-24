import json

import httpx
import pytest

from gateway.config import ProviderConfig
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.base import ProviderError
from gateway.providers.openai_compat import OpenAICompatProvider
from gateway.schemas import ChatRequest

# Shapes copied from the Claude streaming docs, API version 2026-10-21.
CLAUDE_STREAM = [
    {"type": "message_start", "message": {"content": [], "usage": {"input_tokens": 25, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "x"}},
    {"type": "ping"},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "!"}},
    {"type": "some_future_event"},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 15}},
    {"type": "message_stop"},
]


def claude(handler) -> AnthropicProvider:
    provider = AnthropicProvider(ProviderConfig(type="anthropic", base_url="https://claude.test"), "secret")
    provider.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://claude.test",
        headers=provider.client.headers,
    )
    return provider


def message(content="hi", stop_reason="end_turn") -> dict:
    return {
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": content}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 3, "output_tokens": 9},
    }


def request(**fields) -> ChatRequest:
    messages = [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "hi"}]
    return ChatRequest(
        **{"model": "best", "messages": messages, "max_tokens": 100, "temperature": 0.2} | fields
    )


async def test_claude_request_translation():
    sent = {}

    def handler(req: httpx.Request):
        sent.update(json.loads(req.content), headers=dict(req.headers))
        return httpx.Response(200, json=message())

    schema = {"type": "object"}
    fmt = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
    result = await claude(handler).complete(request(response_format=fmt), "claude-x")
    assert (result.text, result.tokens_in, result.tokens_out) == ("hi", 3, 9)
    assert sent["system"] == "Be brief"
    assert sent["messages"] == [{"role": "user", "content": "hi"}]
    assert "temperature" not in sent
    assert sent["output_config"] == {"format": {"type": "json_schema", "schema": schema}}
    assert sent["headers"]["anthropic-version"] == "2026-10-21"
    assert sent["headers"]["x-api-key"] == "secret"


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [("end_turn", "stop"), ("max_tokens", "length"), ("refusal", "content_filter"), ("new_reason", "stop")],
)
async def test_claude_stop_reasons(stop_reason, expected):
    provider = claude(lambda _: httpx.Response(200, json=message(stop_reason=stop_reason)))
    assert (await provider.complete(request(), "m")).finish_reason == expected


async def test_claude_stream():
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in CLAUDE_STREAM)
    events = [e async for e in claude(lambda _: httpx.Response(200, text=body)).stream(request(), "m")]
    assert "".join(e.delta for e in events) == "Hello!"
    assert [e.tokens_in for e in events if e.tokens_in] == [25]
    assert (events[-1].tokens_out, events[-1].finish_reason) == (15, "stop")


async def test_claude_stream_error_event():
    body = 'data: {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}\n\n'
    with pytest.raises(ProviderError) as caught:
        [e async for e in claude(lambda _: httpx.Response(200, text=body)).stream(request(), "m")]
    assert caught.value.retryable


@pytest.mark.parametrize(
    ("status", "retryable", "client_fault"),
    [(400, False, True), (401, False, False), (404, False, False), (429, True, False), (529, True, False)],
)
async def test_error_classes(status, retryable, client_fault):
    with pytest.raises(ProviderError) as caught:
        await claude(lambda _: httpx.Response(status, json={})).complete(request(), "m")
    assert (caught.value.retryable, caught.value.client_fault) == (retryable, client_fault)


async def test_unreadable_answer_is_a_provider_error():
    with pytest.raises(ProviderError):
        await claude(lambda _: httpx.Response(200, json={"odd": 1})).complete(request(), "m")


async def test_timeout_is_retryable(mock, mock_url):
    mock.put("/control/slow", json={"latency_ms": 500})
    cfg = ProviderConfig(type="openai_compat", base_url=f"{mock_url}/v1", timeout_s=0.1)
    provider = OpenAICompatProvider(cfg, "")
    with pytest.raises(ProviderError) as caught:
        await provider.complete(request(), "slow")
    await provider.close()
    assert caught.value.status == 504 and caught.value.retryable


def compatible(handler) -> OpenAICompatProvider:
    provider = OpenAICompatProvider(ProviderConfig(type="openai_compat", base_url="https://g.test"), "k")
    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://g.test")
    return provider


THINKING = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 115}


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (THINKING, 105),
        ({"prompt_tokens": 10, "completion_tokens": 105, "total_tokens": 115}, 105),
        ({"prompt_tokens": 10, "completion_tokens": 5}, 5),
        ({"prompt_tokens": 10, "total_tokens": 110}, 100),
    ],
)
async def test_hidden_thinking_is_billed(usage, expected):
    # No content: thinking used up the token limit.
    body = {"choices": [{"message": {}, "finish_reason": "length"}], "usage": usage}
    result = await compatible(lambda _: httpx.Response(200, json=body)).complete(request(), "m")
    assert (result.text, result.tokens_in, result.tokens_out) == ("", 10, expected)


async def test_hidden_thinking_is_billed_when_streaming():
    chunks = [{"choices": [{"delta": {"content": "hi"}}]}, {"choices": [], "usage": THINKING}]
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    provider = compatible(lambda _: httpx.Response(200, text=text))
    events = [e async for e in provider.stream(request(), "m")]
    assert (events[0].tokens_out, events[-1].tokens_in, events[-1].tokens_out) == (None, 10, 105)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("message", "client_fault"),
    [("API key not valid. Please pass a valid API key.", False), ("Invalid value at 'messages'", True)],
)
async def test_gemini_bad_key_is_not_the_clients_fault(message, client_fault, stream):
    provider = compatible(lambda _: httpx.Response(400, json=[{"error": {"message": message}}]))
    with pytest.raises(ProviderError) as caught:
        if stream:
            [e async for e in provider.stream(request(), "m")]
        else:
            await provider.complete(request(), "m")
    assert caught.value.client_fault is client_fault and not caught.value.retryable
    assert message not in str(caught.value)
