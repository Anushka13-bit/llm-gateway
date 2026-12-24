"""A fake OpenAI-compatible provider. Run with: uvicorn mock_provider.main:create_app --factory --port 9000

Defaults come from the environment. PUT /control/{model} overrides them for one model name.
"""

import asyncio
import json
import os
import random
import re
import uuid
import zlib

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel


class Behaviour(BaseModel):
    latency_ms: int = int(os.getenv("MOCK_LATENCY_MS", "0"))
    chunk_ms: int = int(os.getenv("MOCK_CHUNK_MS", "0"))
    error_rate: float = float(os.getenv("MOCK_ERROR_RATE", "0"))
    error_status: int = 503
    fail_after_chunks: int | None = None
    reply: str | None = None
    # Replies used in order before falling back to `reply`. Lets a test script a conversation.
    replies: list[str] = []
    finish_reason: str = "stop"
    tokens_in: int | None = None
    tokens_out: int | None = None


def create_app() -> FastAPI:
    app = FastAPI()
    behaviours: dict[str, Behaviour] = {}
    seen: list[dict] = []
    streams = {"finished": 0, "aborted": 0}

    @app.put("/control/{model}")
    async def control(model: str, behaviour: Behaviour):
        behaviours[model] = behaviour

    @app.get("/control")
    async def inspect():
        return {"requests": seen, "streams": streams}

    @app.delete("/control")
    async def reset():
        behaviours.clear()
        seen.clear()
        streams.update(finished=0, aborted=0)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        """Counts words, so texts with the same words match and others do not."""
        body = await request.json()
        # MOCK_LATENCY_MS is thinking time. Real embeddings are quick, so it does not apply here.
        b = behaviours.get(body["model"]) or Behaviour(latency_ms=0)
        await asyncio.sleep(b.latency_ms / 1000)
        if random.random() < b.error_rate:
            return JSONResponse({"error": {"message": "mock failure"}}, status_code=b.error_status)
        vector = [0.0] * 768
        for word in re.findall(r"\w+", body["input"].lower()):
            vector[zlib.crc32(word.encode()) % 768] += 1
        return {"data": [{"embedding": vector}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        seen.append(body)
        del seen[:-1000]
        model = body["model"]
        b = behaviours.get(model) or Behaviour()
        await asyncio.sleep(b.latency_ms / 1000)
        if random.random() < b.error_rate:
            return JSONResponse(
                {"error": {"message": f"mock failure for {body}"}}, status_code=b.error_status
            )
        text = b.replies.pop(0) if b.replies else b.reply
        if text is None:
            text = "Mock answer to: " + body["messages"][-1]["content"][:60]
        words = sum(len(m["content"].split()) for m in body["messages"])
        tokens_in = words if b.tokens_in is None else b.tokens_in
        tokens_out = len(text.split()) if b.tokens_out is None else b.tokens_out
        usage = {
            "prompt_tokens": tokens_in,
            "completion_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
        }
        base = {"id": f"mock-{uuid.uuid4().hex[:8]}", "created": 0, "model": model}
        if not body.get("stream"):
            message = {"role": "assistant", "content": text}
            choice = {"index": 0, "message": message, "finish_reason": b.finish_reason}
            return base | {"object": "chat.completion", "choices": [choice], "usage": usage}

        async def generate():
            def chunk(delta, finish=None):
                choice = {"index": 0, "delta": delta, "finish_reason": finish}
                return base | {"object": "chat.completion.chunk", "choices": [choice]}

            done = False
            try:
                for n, word in enumerate(text.split(" ")):
                    if n == b.fail_after_chunks:
                        done = True
                        return
                    piece = word if n == 0 else " " + word
                    yield f"data: {json.dumps(chunk({'content': piece}))}\n\n"
                    await asyncio.sleep(b.chunk_ms / 1000)
                yield f"data: {json.dumps(chunk({}, b.finish_reason))}\n\n"
                yield f"data: {json.dumps(base | {'choices': [], 'usage': usage})}\n\n"
                yield "data: [DONE]\n\n"
                done = True
            finally:
                streams["finished" if done else "aborted"] += 1

        return StreamingResponse(generate(), media_type="text/event-stream")

    return app
