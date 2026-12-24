import json
import re
import time
from collections.abc import AsyncGenerator, Callable

import anyio
from fastapi.responses import StreamingResponse

from gateway.schemas import ChatResult


def event(data: dict) -> str:
    return f"data: {json.dumps(data)}\n\n"


DONE = "data: [DONE]\n\n"


def pieces(text: str) -> list[str]:
    """Split a stored answer for replay. Joining the pieces gives back exactly the same text."""
    return re.split(r"(?<=\s)(?=\S)", text)


def usage_body(tokens_in: int, tokens_out: int) -> dict:
    return {
        "prompt_tokens": tokens_in,
        "completion_tokens": tokens_out,
        "total_tokens": tokens_in + tokens_out,
    }


def chunk(completion_id: str, model: str, delta: dict, finish: str | None = None) -> dict:
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def full_response(completion_id: str, model: str, result: ChatResult) -> dict:
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result.text},
                "finish_reason": result.finish_reason,
            }
        ],
        "usage": usage_body(result.tokens_in, result.tokens_out),
    }


class SSEResponse(StreamingResponse):
    """A stream that always closes its source and always calls on_close.

    A client can disconnect before the generator has started, and then the generator's own
    `finally` never runs. Cleanup that must happen (settling budgets, logging) goes in on_close.
    """

    def __init__(self, source: AsyncGenerator, headers: dict, on_close: Callable[[], None]):
        super().__init__(source, media_type="text/event-stream", headers=headers)
        self.source, self.on_close = source, on_close

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.on_close()
            with anyio.CancelScope(shield=True):
                await self.source.aclose()
