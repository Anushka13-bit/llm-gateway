"""Adapter for anything that speaks the OpenAI chat API: hosted providers, Ollama, vLLM, the mock."""

import json

from gateway.config import ProviderConfig
from gateway.providers.base import HttpProvider, ProviderError, check_status
from gateway.schemas import ChatRequest, ChatResult, StreamEvent


class OpenAICompatProvider(HttpProvider):
    def __init__(self, cfg: ProviderConfig, key: str):
        super().__init__(cfg, {"Authorization": f"Bearer {key}"} if key else {})
        self.max_tokens_param = cfg.max_tokens_param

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
        async with self.connect() as client:
            response = await client.post("/chat/completions", json=self.payload(req, model, False))
            check_status(response)
            data = response.json()
            choice, usage = data["choices"][0], data["usage"]
            return ChatResult(
                text=choice["message"]["content"] or "",
                tokens_in=usage["prompt_tokens"],
                tokens_out=usage["completion_tokens"],
                finish_reason=choice.get("finish_reason") or "stop",
            )

    async def embed(self, text: str, model: str) -> list[float]:
        async with self.connect() as client:
            response = await client.post("/embeddings", json={"model": model, "input": text})
            check_status(response)
            return response.json()["data"][0]["embedding"]

    async def stream(self, req: ChatRequest, model: str):
        async with (
            self.connect() as client,
            client.stream("POST", "/chat/completions", json=self.payload(req, model, True)) as response,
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
