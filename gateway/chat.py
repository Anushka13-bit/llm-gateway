import asyncio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from gateway import guardrails, sse
from gateway.auth import Auth, authenticate
from gateway.call import Call
from gateway.config import Backend
from gateway.cost import cost_usd, estimate_prompt, estimate_tokens
from gateway.errors import GatewayError
from gateway.providers.base import ProviderError
from gateway.routing.router import choose_alias, first_success
from gateway.schemas import ChatRequest, ChatResult, StreamEvent, parse_chat_request

router = APIRouter()


def as_gateway_error(exc: ProviderError) -> GatewayError:
    if exc.client_fault:
        return GatewayError(400, "The provider rejected the request as invalid", "provider_rejected")
    return GatewayError(502, f"Upstream failure: {exc}", "upstream_error")


@router.get("/v1/models")
async def models(request: Request, auth: Auth = Depends(authenticate)):
    state = request.app.state
    names = [a for a, backends in state.tiers.items() if backends]
    if state.config.auto and names:
        names.append("auto")
    data = [
        {"id": n, "object": "model", "created": 0, "owned_by": "gateway"} for n in names if auth.may_use(n)
    ]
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
    known = req.model in state.tiers or (req.model == "auto" and state.config.auto)
    if not known:
        raise GatewayError(400, f"Unknown model: {req.model}", "unknown_model")
    if not call.auth.may_use(req.model):
        raise GatewayError(403, f"This key may not use model: {req.model}", "model_not_allowed")
    call.keep_prompt(req.messages, redacted=False)
    with call.trace.span("guardrails") as attrs:
        attrs |= guardrails.check_input(state.config.guardrails, req)
    if attrs["flagged"]:
        call.flag("possible-injection")
    call.keep_prompt(req.messages, redacted=True)
    backends = route(call, req)
    req.max_tokens = req.max_tokens or state.config.default_max_tokens
    await hold_budget(call, req, backends)

    async def answer(backend: Backend, attempt: int) -> ChatResult:
        call.row |= {"model_used": backend.model, "backend": backend.provider}
        with call.trace.span(
            "provider_call", provider=backend.provider, model=backend.model, attempt=attempt
        ) as attrs:
            result = await state.providers[backend.provider].complete(req, backend.model)
            attrs |= {"tokens_in": result.tokens_in, "tokens_out": result.tokens_out}
            return result

    async def open_stream(backend: Backend, attempt: int) -> UpstreamStream:
        # Headers are sent with the first chunk, so falling back is only possible until then.
        call.row |= {"model_used": backend.model, "backend": backend.provider}
        stream = UpstreamStream(call, req, backend, attempt)
        await stream.open()
        return stream

    try:
        async with asyncio.timeout(state.config.resilience.deadline_s):
            backend, reply = await first_success(call, backends, open_stream if req.stream else answer)
    except ProviderError as exc:
        raise as_gateway_error(exc) from exc
    except TimeoutError as exc:
        raise GatewayError(504, "No provider answered in time", "deadline_exceeded") from exc
    call.headers["X-Gateway-Model"] = backend.model

    if req.stream:
        # The generator may never start if the client is already gone, so closing is the response's job.
        return sse.SSEResponse(stream_body(call, req, reply), call.headers, on_close=reply.on_close)
    call.charge(backend, reply.tokens_in, reply.tokens_out)
    check_output(call, req, reply)
    call.headers["X-Gateway-Cost-USD"] = f"{call.cost:.8f}"
    call.finish("ok", 200)
    return JSONResponse(sse.full_response(call.completion_id, req.model, reply), headers=call.headers)


def route(call: Call, req: ChatRequest) -> list[Backend]:
    tiers = call.state.tiers
    alias, reason = req.model, "requested"
    if alias == "auto":
        alias, reason = choose_alias(call.state.config.auto, req, call.auth.tenant)
        if not tiers[alias]:
            # The chosen tier has no provider key configured. Any working tier beats an error.
            usable = next((a for a, backends in tiers.items() if backends), alias)
            alias, reason = usable, f"{reason}, but {alias} has no provider"
    with call.trace.span("route", alias=alias, reason=reason):
        if not tiers[alias]:
            raise GatewayError(503, f"No provider is configured for model: {alias}", "no_backend")
    return tiers[alias]


def check_output(call: Call, req: ChatRequest, reply: ChatResult) -> None:
    with call.trace.span("output_check") as attrs:
        reply.text, attrs["redacted"] = guardrails.clean_output(call.state.config.guardrails, reply.text)
        if req.wants_json:
            attrs["valid_json"] = guardrails.valid_json(req, reply.text)
            if not attrs["valid_json"]:
                call.flag("invalid-json")
    call.answer = reply.text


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

    def __init__(self, call: Call, req: ChatRequest, backend: Backend, attempt: int):
        self.call, self.req, self.backend = call, req, backend
        self.events = call.state.providers[backend.provider].stream(req, backend.model)
        self.opening: list[StreamEvent] = []
        self.parts: list[str] = []
        self.tokens_in = self.tokens_out = None
        self.finish_reason = "stop"
        self.span = call.trace.span(
            "provider_call", provider=backend.provider, model=backend.model, attempt=attempt
        )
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
        self.call.answer = self.text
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
        # The text has already been sent, so for streams this is a record and not a filter.
        if req.wants_json:
            call.trace.add("output_check", 0, valid_json=guardrails.valid_json(req, stream.text))
        yield chunk({}, stream.finish_reason)
        if req.stream_options.include_usage:
            usage = sse.usage_body(stream.tokens_in, stream.tokens_out)
            yield sse.event(sse.chunk(call.completion_id, req.model, {}) | {"choices": [], "usage": usage})
        call.finish("ok", 200)
        yield sse.DONE
    except ProviderError as exc:
        error = as_gateway_error(exc)
        call.state.breakers[stream.backend.provider].failure()
        stream.charge()
        call.finish("error", 200, error.code)
        yield sse.event(error.body())
    finally:
        await stream.events.aclose()
