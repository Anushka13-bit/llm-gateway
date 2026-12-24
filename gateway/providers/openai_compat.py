"""Adapter for anything that speaks the OpenAI chat API: hosted providers, Ollama, vLLM, the mock."""

import json
from contextlib import asynccontextmanager

import httpx

from gateway.config import ProviderConfig
from gateway.providers.base import ProviderError
from gateway.schemas import ChatRequest, ChatResult, StreamEvent


@asynccontextmanager
async def upstream_errors():
    try:
        yield
    except httpx.TimeoutException:
        raise ProviderError(504, "provider timed out") from None
    except httpx.TransportError as exc:
        raise ProviderError(502, f"provider connection failed ({type(exc).__name__})") from None
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise ProviderError(502, "provider sent a response we could not read") from None


def check_status(response: httpx.Response) -> None:
    # The provider's body may echo the prompt, so only its status is kept.
    if response.status_code != 200:
        raise ProviderError(response.status_code, f"provider returned HTTP {response.status_code}")


class OpenAICompatProvider:
    def __init__(self, cfg: ProviderConfig, key: str):
        self.max_tokens_param = cfg.max_tokens_param
        self.client = httpx.AsyncClient(
            base_url=cfg.base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=httpx.Timeout(cfg.timeout_s, connect=5),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=100),
        )

    async def close(self) -> None:
        await self.client.aclose()

    def payload(self, req: ChatRequest, model: str, stream: bool) -> dict:
        body = {"model": model, "messages": [m.model_dump() for m in req.messages], "stream": stream}
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.max_tokens is not None:
            body[self.max_tokens_param] = req.max_tokens
        if req.response_format is not None:
            body["response_format"] = req.response_format
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    async def complete(self, req: ChatRequest, model: str) -> ChatResult:
        async with upstream_errors():
            response = await self.client.post("/chat/completions", json=self.payload(req, model, False))
            check_status(response)
            data = response.json()
            choice, usage = data["choices"][0], data["usage"]
            return ChatResult(
                text=choice["message"]["content"] or "",
                tokens_in=usage["prompt_tokens"],
                tokens_out=usage["completion_tokens"],
                finish_reason=choice.get("finish_reason") or "stop",
            )

    async def stream(self, req: ChatRequest, model: str):
        async with (
            upstream_errors(),
            self.client.stream("POST", "/chat/completions", json=self.payload(req, model, True)) as response,
        ):
            check_status(response)
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                chunk = json.loads(data)
                if "error" in chunk:
                    raise ProviderError(502, "provider failed during the stream")
                choice = chunk["choices"][0] if chunk.get("choices") else {}
                usage = chunk.get("usage") or {}
                yield StreamEvent(
                    delta=(choice.get("delta") or {}).get("content") or "",
                    tokens_in=usage.get("prompt_tokens"),
                    tokens_out=usage.get("completion_tokens"),
                    finish_reason=choice.get("finish_reason"),
                )
            raise ProviderError(502, "provider ended the stream early")
