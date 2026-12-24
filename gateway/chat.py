import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway import sse
from gateway.errors import GatewayError
from gateway.providers.base import ProviderError
from gateway.schemas import parse_chat_request

router = APIRouter()


def as_gateway_error(exc: ProviderError) -> GatewayError:
    if exc.client_fault:
        return GatewayError(400, "The provider rejected the request as invalid", "provider_rejected")
    return GatewayError(502, f"Upstream failure: {exc}", "upstream_error")


@router.post("/v1/chat/completions")
async def chat(request: Request):
    state = request.app.state
    req = parse_chat_request(await request.body())
    tier = state.config.models.get(req.model)
    if tier is None:
        raise GatewayError(400, f"Unknown model: {req.model}", "unknown_model")
    req.max_tokens = req.max_tokens or state.config.default_max_tokens
    backend = tier.backends[0]
    provider = state.providers[backend.provider]
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"

    if not req.stream:
        try:
            result = await provider.complete(req, backend.model)
        except ProviderError as exc:
            raise as_gateway_error(exc) from exc
        return JSONResponse(sse.full_response(completion_id, req.model, result))

    events = provider.stream(req, backend.model)
    try:
        # Headers are sent with the first chunk, so a dead provider must be noticed before that.
        first = await anext(events)
    except ProviderError as exc:
        raise as_gateway_error(exc) from exc

    async def body():
        tokens_in = tokens_out = 0
        finish = "stop"
        try:
            yield sse.event(sse.chunk(completion_id, req.model, {"role": "assistant", "content": ""}))
            item = first
            while item is not None:
                if item.delta:
                    yield sse.event(sse.chunk(completion_id, req.model, {"content": item.delta}))
                tokens_in = item.tokens_in if item.tokens_in is not None else tokens_in
                tokens_out = item.tokens_out if item.tokens_out is not None else tokens_out
                finish = item.finish_reason or finish
                item = await anext(events, None)
            yield sse.event(sse.chunk(completion_id, req.model, {}, finish))
            if req.stream_options.include_usage:
                usage = sse.chunk(completion_id, req.model, {}) | {"choices": []}
                yield sse.event(usage | {"usage": sse.usage_body(tokens_in, tokens_out)})
            yield sse.DONE
        except ProviderError as exc:
            yield sse.event(as_gateway_error(exc).body())
        finally:
            await events.aclose()

    return sse.SSEResponse(body(), {}, on_close=lambda: None)
