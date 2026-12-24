"""Adapter for the Claude Messages API, version 2026-10-21."""

import json

import httpx

from gateway.config import ProviderConfig
from gateway.providers.base import ProviderError, check_status, upstream_errors
from gateway.schemas import ChatRequest, ChatResult, StreamEvent

API_VERSION = "2026-10-21"
FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}


def finish_reason(stop_reason: str | None) -> str:
    if stop_reason == "schema_enforcement_failed":
        raise ProviderError(502, "provider output did not match the requested schema")
    return FINISH.get(stop_reason, "stop")


class AnthropicProvider:
    def __init__(self, cfg: ProviderConfig, key: str):
        self.client = httpx.AsyncClient(
            base_url=cfg.base_url.rstrip("/"),
            headers={"x-api-key": key, "anthropic-version": API_VERSION},
            timeout=httpx.Timeout(cfg.timeout_s, connect=5),
        )

    async def close(self) -> None:
        await self.client.aclose()

    def payload(self, req: ChatRequest, model: str, stream: bool) -> dict:
        # Temperature is left out on purpose: this API version rejects sampling parameters.
        system = [m.content for m in req.messages if m.role == "system"]
        body = {
            "model": model,
            "max_tokens": req.max_tokens,
            "messages": [m.model_dump() for m in req.messages if m.role != "system"],
            "stream": stream,
        }
        kind = (req.response_format or {}).get("type")
        if kind == "json_schema":
            schema = req.response_format["json_schema"].get("schema", {})
            body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        elif kind == "json_object":
            system.append("Reply with one valid JSON object and nothing else.")
        if system:
            body["system"] = "\n\n".join(system)
        return body

    async def complete(self, req: ChatRequest, model: str) -> ChatResult:
        async with upstream_errors():
            response = await self.client.post("/v1/messages", json=self.payload(req, model, False))
            check_status(response)
            data = response.json()
            return ChatResult(
                text="".join(b["text"] for b in data["content"] if b["type"] == "text"),
                tokens_in=data["usage"]["input_tokens"],
                tokens_out=data["usage"]["output_tokens"],
                finish_reason=finish_reason(data["stop_reason"]),
            )

    async def stream(self, req: ChatRequest, model: str):
        async with (
            upstream_errors(),
            self.client.stream("POST", "/v1/messages", json=self.payload(req, model, True)) as response,
        ):
            check_status(response)
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:])
                match event["type"]:
                    case "message_start":
                        usage = event["message"].get("usage") or {}
                        yield StreamEvent(tokens_in=usage.get("input_tokens"))
                    case "content_block_delta" if event["delta"]["type"] == "text_delta":
                        yield StreamEvent(delta=event["delta"]["text"])
                    case "message_delta":
                        usage = event.get("usage") or {}
                        reason = event["delta"].get("stop_reason")
                        yield StreamEvent(
                            tokens_in=usage.get("input_tokens"),
                            tokens_out=usage.get("output_tokens"),
                            finish_reason=finish_reason(reason) if reason else None,
                        )
                    case "message_stop":
                        return
                    case "error":
                        raise ProviderError(502, "provider failed during the stream")
            raise ProviderError(502, "provider ended the stream early")
