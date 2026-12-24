import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from gateway import sse
from gateway.auth import Auth, authenticate
from gateway.call import Call
from gateway.errors import GatewayError
from gateway.providers.base import ProviderError
from gateway.schemas import ChatRequest, StreamEvent, parse_chat_request

router = APIRouter()


def as_gateway_error(exc: ProviderError) -> GatewayError:
    if exc.client_fault:
        return GatewayError(400, "The provider rejected the request as invalid", "provider_rejected")
    return GatewayError(502, f"Upstream failure: {exc}", "upstream_error")


@router.get("/v1/models")
async def models(request: Request, auth: Auth = Depends(authenticate)):
    names = [a for a, backends in request.app.state.tiers.items() if backends and auth.may_use(a)]
    data = [{"id": n, "object": "model", "created": 0, "owned_by": "gateway"} for n in names]
    return {"object": "list", "data": data}


@router.post("/v1/chat/completions")
async def chat(request: Request, auth: Auth = Depends(authenticate)):
    call = Call(request.app.state, auth)
    try:
        return await handle(call, await request.body())
    except GatewayError as exc:
        call.finish("rejected" if exc.status < 500 else "error", exc.status, exc.code)
        exc.headers |= call.headers
        raise
    except BaseException:
        call.finish("error", 500, "internal_error")
        raise


async def handle(call: Call, raw: bytes):
    state = call.state
    req = parse_chat_request(raw)
    call.row |= {"model_requested": req.model, "stream": req.stream}
    backends = state.tiers.get(req.model)
    if backends is None:
        raise GatewayError(400, f"Unknown model: {req.model}", "unknown_model")
    if not call.auth.may_use(req.model):
        raise GatewayError(403, f"This key may not use model: {req.model}", "model_not_allowed")
    if not backends:
        raise GatewayError(503, f"No provider is configured for model: {req.model}", "no_backend")
    req.max_tokens = req.max_tokens or state.config.default_max_tokens
    backend = backends[0]
    provider = state.providers[backend.provider]
    call.row |= {"model_used": backend.model, "backend": backend.provider}

    if not req.stream:
        sent = time.perf_counter()
        try:
            result = await provider.complete(req, backend.model)
        except ProviderError as exc:
            raise as_gateway_error(exc) from exc
        finally:
            call.row["upstream_ms"] = (time.perf_counter() - sent) * 1000
        call.row |= {"tokens_in": result.tokens_in, "tokens_out": result.tokens_out}
        call.finish("ok", 200)
        return JSONResponse(sse.full_response(call.completion_id, req.model, result), headers=call.headers)

    events = provider.stream(req, backend.model)
    try:
        # Headers are sent with the first chunk, so a dead provider must be noticed before that.
        opening = await read_until_text(events)
    except ProviderError as exc:
        raise as_gateway_error(exc) from exc
    return sse.SSEResponse(
        stream_body(call, req, opening, events),
        call.headers,
        on_close=lambda: call.finish("cancelled", 200, "client_disconnected"),
    )


async def read_until_text(events) -> list[StreamEvent]:
    opening = []
    async for event in events:
        opening.append(event)
        if event.delta or event.finish_reason:
            break
    return opening


async def stream_body(call: Call, req: ChatRequest, opening: list[StreamEvent], events):
    finish = "stop"

    async def everything():
        for event in opening:
            yield event
        async for event in events:
            yield event

    def chunk(delta: dict, finish: str | None = None) -> dict:
        return sse.chunk(call.completion_id, req.model, delta, finish)

    try:
        yield sse.event(chunk({"role": "assistant", "content": ""}))
        async for event in everything():
            if event.tokens_in is not None:
                call.row["tokens_in"] = event.tokens_in
            if event.tokens_out is not None:
                call.row["tokens_out"] = event.tokens_out
            finish = event.finish_reason or finish
            if event.delta:
                yield sse.event(chunk({"content": event.delta}))
        yield sse.event(chunk({}, finish))
        if req.stream_options.include_usage:
            usage = sse.usage_body(call.row.get("tokens_in") or 0, call.row.get("tokens_out") or 0)
            yield sse.event(chunk({}) | {"choices": [], "usage": usage})
        call.finish("ok", 200)
        yield sse.DONE
    except ProviderError as exc:
        error = as_gateway_error(exc)
        call.finish("error", 200, error.code)
        yield sse.event(error.body())
    finally:
        await events.aclose()
