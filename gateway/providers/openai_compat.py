"""Adapter for anything that speaks the OpenAI chat API: hosted providers, Ollama, vLLM, the mock."""

import json

import httpx

from gateway.config import ProviderConfig
from gateway.providers.base import ProviderError, check_status, upstream_errors
from gateway.schemas import ChatRequest, ChatResult, StreamEvent


async def check(response: httpx.Response) -> None:
    # Gemini answers 400 to a bad key. That is our fault and not the client's, so the next backend should
    # be tried. The body is only searched, never kept: it may echo the prompt.
    if response.status_code == 400 and b"api key" in (await response.aread()).lower().replace(b"_", b" "):
        raise ProviderError(401, "provider rejected our API key")
    check_status(response)


def billed(usage: dict) -> dict:
    """Token counts. Hidden thinking is billed as output but may be counted only in the total."""
    tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if tokens_in is not None:
        tokens_out = max(tokens_out or 0, (usage.get("total_tokens") or 0) - tokens_in)
    return {"tokens_in": tokens_in, "tokens_out": tokens_out}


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
            await check(response)
            data = response.json()
            choice, usage = data["choices"][0], data["usage"]
            usage["prompt_tokens"]  # an answer without usage cannot be billed, so it is an error
            return ChatResult(
                # Left out when thinking used up max_tokens.
                text=choice["message"].get("content") or "",
                **billed(usage),
                finish_reason=choice.get("finish_reason") or "stop",
            )

    async def embed(self, text: str, model: str) -> list[float]:
        async with upstream_errors():
            response = await self.client.post("/embeddings", json={"model": model, "input": text})
            await check(response)
            return response.json()["data"][0]["embedding"]

    async def stream(self, req: ChatRequest, model: str):
        async with (
            upstream_errors(),
            self.client.stream("POST", "/chat/completions", json=self.payload(req, model, True)) as response,
        ):
            await check(response)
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
                yield StreamEvent(
                    delta=(choice.get("delta") or {}).get("content") or "",
                    **billed(chunk.get("usage") or {}),
                    finish_reason=choice.get("finish_reason"),
                )
            raise ProviderError(502, "provider ended the stream early")
