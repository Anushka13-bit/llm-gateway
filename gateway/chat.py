from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from gateway import sse
from gateway.auth import Auth, authenticate
from gateway.call import Call
from gateway.config import Backend
from gateway.cost import cost_usd, estimate_prompt, estimate_tokens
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
    call = Call(request.app.state, auth, request.state.started)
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
    with call.trace.span("rate_limit"):
        await state.limiter.check_requests(call.auth)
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
    with call.trace.span("route", alias=req.model, provider=backend.provider, model=backend.model):
        call.row |= {"model_used": backend.model, "backend": backend.provider}
        call.headers["X-Gateway-Model"] = backend.model
    provider = state.providers[backend.provider]
    await hold_budget(call, req, [backend])

    if not req.stream:
        try:
            with call.trace.span("provider_call", provider=backend.provider, model=backend.model) as attrs:
                result = await provider.complete(req, backend.model)
                attrs |= {"tokens_in": result.tokens_in, "tokens_out": result.tokens_out}
        except ProviderError as exc:
            raise as_gateway_error(exc) from exc
        call.charge(backend, result.tokens_in, result.tokens_out)
        call.headers["X-Gateway-Cost-USD"] = f"{call.cost:.8f}"
        call.finish("ok", 200)
        return JSONResponse(sse.full_response(call.completion_id, req.model, result), headers=call.headers)

    stream = UpstreamStream(call, req, backend)
    try:
        # Headers are sent with the first chunk, so a dead provider must be noticed before that.
        await stream.open()
    except ProviderError as exc:
        raise as_gateway_error(exc) from exc
    # The generator may never start if the client is already gone, so closing is the response's job.
    return sse.SSEResponse(stream_body(call, req, stream), call.headers, on_close=stream.on_close)


async def hold_budget(call: Call, req: ChatRequest, backends: list[Backend]) -> None:
    """Reserve the most this request could cost, at the most expensive backend that might answer."""
    prompt = estimate_prompt(req.messages)
    worst = max(cost_usd(b.price, prompt, req.max_tokens) for b in backends)
    with call.trace.span("budget", reserved_usd=worst):
        await call.state.limiter.check_tokens(call.auth, prompt)
        call.tokens_held = prompt
        call.hold = await call.state.limiter.reserve(call.auth, worst)


class UpstreamStream:
    """A provider stream that keeps count of what was used, however it ends."""

    def __init__(self, call: Call, req: ChatRequest, backend: Backend):
        self.call, self.req, self.backend = call, req, backend
        self.events = call.state.providers[backend.provider].stream(req, backend.model)
        self.opening: list[StreamEvent] = []
        self.parts: list[str] = []
        self.tokens_in = self.tokens_out = None
        self.finish_reason = "stop"
        self.span = call.trace.span("provider_call", provider=backend.provider, model=backend.model)
        self.charged = False

    async def open(self) -> None:
        self.span.__enter__()
        try:
            async for event in self.events:
                self.opening.append(event)
                if event.delta or event.finish_reason:
                    break
        except BaseException as exc:
            self.span.__exit__(type(exc), exc, exc.__traceback__)
            raise

    async def deltas(self):
        for event in self.opening:
            if text := self._count(event):
                yield text
        async for event in self.events:
            if text := self._count(event):
                yield text

    def _count(self, event: StreamEvent) -> str:
        if event.tokens_in is not None:
            self.tokens_in = event.tokens_in
        if event.tokens_out is not None:
            self.tokens_out = event.tokens_out
        self.finish_reason = event.finish_reason or self.finish_reason
        self.parts.append(event.delta)
        return event.delta

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def charge(self) -> None:
        """Charge once. If the stream was cut before the provider reported usage, estimate it."""
        if self.charged:
            return
        self.charged = True
        estimated = self.tokens_in is None or self.tokens_out is None
        if self.tokens_in is None:
            self.tokens_in = estimate_prompt(self.req.messages)
        if self.tokens_out is None:
            self.tokens_out = estimate_tokens(self.text)
        self.call.charge(self.backend, self.tokens_in, self.tokens_out, estimated)

    def on_close(self) -> None:
        self.charge()
        self.call.finish("cancelled", 200, "client_disconnected")


async def stream_body(call: Call, req: ChatRequest, stream: UpstreamStream):
    def chunk(delta: dict, finish: str | None = None) -> str:
        return sse.event(sse.chunk(call.completion_id, req.model, delta, finish))

    try:
        yield chunk({"role": "assistant", "content": ""})
        async for text in stream.deltas():
            yield chunk({"content": text})
        stream.charge()
        yield chunk({}, stream.finish_reason)
        if req.stream_options.include_usage:
            usage = sse.usage_body(stream.tokens_in, stream.tokens_out)
            yield sse.event(sse.chunk(call.completion_id, req.model, {}) | {"choices": [], "usage": usage})
        call.finish("ok", 200)
        yield sse.DONE
    except ProviderError as exc:
        error = as_gateway_error(exc)
        stream.charge()
        call.finish("error", 200, error.code)
        yield sse.event(error.body())
    finally:
        await stream.events.aclose()
