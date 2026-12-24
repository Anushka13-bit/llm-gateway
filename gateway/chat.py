import asyncio
import logging
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from gateway import guardrails, sse
from gateway.auth import DB_ERRORS, Auth, authenticate
from gateway.cache import Hit, skip_reason
from gateway.call import Call
from gateway.config import Backend
from gateway.cost import cost_usd, estimate_prompt, estimate_tokens
from gateway.errors import GatewayError
from gateway.providers.base import ProviderError
from gateway.recovery import REWRITE_TOKENS, SAVE_FEEDBACK, Step, rewrite_request
from gateway.routing.cascade import escalate
from gateway.routing.router import choose_alias, complete, first_success
from gateway.schemas import ChatRequest, ChatResult, Message, StreamEvent, parse_chat_request

router = APIRouter()
log = logging.getLogger("gateway")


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
        return await handle(call, await request.body(), request.headers)
    except GatewayError as exc:
        call.finish("rejected" if exc.status < 500 else "error", exc.status, exc.code)
        exc.headers |= call.headers
        raise
    except HTTPException as exc:
        # Raised while reading a body that is over the size limit.
        call.finish("rejected", exc.status_code, "request_too_large")
        raise
    except ClientDisconnect:
        call.finish("cancelled", 400, "client_disconnected")
        return Response(status_code=400)  # nobody is left to read it
    except BaseException:
        call.finish("error", 500, "internal_error")
        raise


async def handle(call: Call, raw: bytes, headers):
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
        checks = guardrails.check_input(state.config.guardrails, req)
        attrs |= checks
    if checks["flagged"]:
        call.flag("possible-injection")
    call.keep_prompt(req.messages, redacted=True)
    alias, backends, strong = route(call, req)
    call.tier = alias
    req.max_tokens = req.max_tokens or state.config.default_max_tokens
    if state.recovery:
        session, user = headers.get("x-session-id"), headers.get("x-user-id") or req.user
        call.recovery = await state.recovery.check(call, req, session, user)
    if state.cache:
        # Placeholders hide what was asked: "[CARD]" stands for any card. Suspicious prompts could
        # plant a bad answer for others.
        unsafe = "redacted" if checks["pii"] else "flagged" if checks["flagged"] else None
        bypass = headers.get("x-cache", "").lower() == "bypass"
        off = "bypass" if bypass else None if call.auth.cache_answers else "tenant_off"
        hit = await find_cached(call, req, alias, backends + strong, off or unsafe)
        if hit:
            return await serve_cached(call, req, hit)
    step = await hold_budget(call, req, alias, backends, strong)
    if step:
        # The ordinary backends stay as a fallback: asking again must never make things worse.
        backends = step.backends + [b for b in backends if b not in step.backends]
        call.tier, strong = step.alias, []

    async def open_stream(backend: Backend, attempt: int) -> UpstreamStream:
        # Headers are sent with the first chunk, so falling back is only possible until then.
        call.row |= {"model_used": backend.model, "backend": backend.provider}
        stream = UpstreamStream(call, req, backend, attempt)
        await stream.open()
        return stream

    deadline = asyncio.get_running_loop().time() + state.config.resilience.deadline_s
    try:
        async with asyncio.timeout_at(deadline):
            if step and step.level == 2:
                await rewrite(call, req, step)
            elif step:
                req.messages = step.messages
            if req.stream:
                backend, reply = await first_success(call, backends, open_stream)
            else:
                # If the whole cheap tier is down, the strong one answers directly.
                backend, reply = await complete(call, req, backends + strong)
    except ProviderError as exc:
        raise as_gateway_error(exc) from exc
    except TimeoutError as exc:
        raise GatewayError(504, "No provider answered in time", "deadline_exceeded") from exc
    if strong and backend not in strong:
        backend, reply = await escalate(call, req, strong, backend, reply, deadline)
    if backend in strong:
        call.tier = state.config.auto.cascade.strong
    if step and backend not in step.backends:
        call.tier = alias
        if step.level == 1:
            call.intervene(0, "the stronger tier failed")
    call.headers["X-Gateway-Model"] = backend.model

    if req.stream:
        # The generator may never start if the client is already gone, so closing is the response's job.
        return sse.SSEResponse(stream_body(call, req, reply), call.headers, on_close=reply.on_close)
    check_output(call, req, reply)
    await keep_answer(call, req, backend, reply)
    call.headers["X-Gateway-Cost-USD"] = f"{call.cost:.8f}"
    call.finish("ok", 200)
    return JSONResponse(sse.full_response(call.completion_id, req.model, reply), headers=call.headers)


async def find_cached(call: Call, req: ChatRequest, alias: str, backends: list, skip: str | None):
    """The cached answer, or None. On a miss, remembers where this answer should be stored."""
    cache, check = call.state.cache, call.recovery
    skip = skip or skip_reason(req)
    hit = None
    if check and check.reask:
        if not skip or check.evicted:
            call.intervene(0, f"score {check.score:.2f}")
        if not skip:
            skip, check.skipped_hit = "reask", check.evicted
    with call.trace.span("cache_lookup") as attrs:
        if skip:
            status, attrs["reason"] = "skip", skip
        else:
            scope = cache.scope(req, alias, backends)
            text = req.messages[-1].content
            if check and check.question.vector and check.question.text == text:
                vector = check.question.vector
            else:
                vector = await cache.embed(text, attrs)
            if vector:
                hit, call.cache_slot = await cache.lookup(call.auth.tenant_id, scope, text, vector, attrs)
            if hit and check and await call.state.recovery.same_entry(call, check, hit.entry_id):
                # The cache is about to repeat the answer this conversation is asking to replace.
                hit = call.cache_slot = None
                attrs["reason"], check.skipped_hit = "reask", check.evicted
                call.intervene(0, "the cache matched the rejected answer")
            status = "hit" if hit else "miss"
        attrs["status"] = status
    call.row["cache_status"] = call.headers["X-Gateway-Cache"] = status
    return hit


async def serve_cached(call: Call, req: ChatRequest, hit: Hit):
    call.state.background.spawn(call.state.cache.count_hit(hit.entry_id))
    call.row["model_used"] = call.headers["X-Gateway-Model"] = hit.model
    call.answer = hit.result.text
    if req.stream:
        return sse.SSEResponse(
            replay(call, req, hit),
            call.headers,
            on_close=lambda: call.finish("cancelled", 200, "client_disconnected"),
        )
    await remember_turn(call, hit.entry_id)
    call.headers["X-Gateway-Cost-USD"] = f"{call.cost:.8f}"
    call.finish("ok", 200)
    return JSONResponse(sse.full_response(call.completion_id, req.model, hit.result), headers=call.headers)


async def replay(call: Call, req: ChatRequest, hit: Hit):
    def chunk(delta: dict) -> str:
        return sse.event(sse.chunk(call.completion_id, req.model, delta))

    yield chunk({"role": "assistant", "content": ""})
    for piece in sse.pieces(hit.result.text):
        yield chunk({"content": piece})
    await remember_turn(call, hit.entry_id)
    for part in stream_end(call, req, hit.result):
        yield part


def stream_end(call: Call, req: ChatRequest, result: ChatResult):
    """The closing events of a successful stream. The request is logged before the last one."""
    yield sse.event(sse.chunk(call.completion_id, req.model, {}, result.finish_reason))
    if req.stream_options.include_usage:
        usage = sse.usage_body(result.tokens_in, result.tokens_out)
        yield sse.event(sse.chunk(call.completion_id, req.model, {}) | {"choices": [], "usage": usage})
    call.finish("ok", 200)
    yield sse.DONE


async def keep_answer(call: Call, req: ChatRequest, backend: Backend, answer: ChatResult) -> None:
    """Cache the answer if it may be reused, and add the turn to the conversation."""
    store = store_answer(call, req, backend, answer)
    if not call.recovery:
        if store:
            call.state.background.spawn(store)
        return
    # Stored before the reply ends, so that a complaint about this answer can always find its entry.
    entry_id = None
    if store:
        try:
            entry_id = await store
        except DB_ERRORS as exc:
            log.warning("answer not cached: %s", type(exc).__name__)
    await remember_turn(call, entry_id)


async def remember_turn(call: Call, entry_id: int | None) -> None:
    if call.recovery:
        await call.state.recovery.remember(call.recovery, call.trace_id, call.tier, entry_id)


def store_answer(call: Call, req: ChatRequest, backend: Backend, answer: ChatResult):
    """The pending write of a complete, usable answer, or None.

    Truncated, empty or invalid ones are never stored.
    """
    if not call.cache_slot or answer.finish_reason != "stop" or not answer.text.strip():
        return
    if req.wants_json and not guardrails.valid_json(req, answer.text):
        return
    # Streamed answers were not cleaned on the way out, so clean them before others can see them.
    text, _ = guardrails.clean_output(call.state.config.guardrails, answer.text)
    clean = ChatResult(text, answer.tokens_in, answer.tokens_out)
    return call.state.cache.store(call.auth.tenant_id, call.cache_slot, backend.model, clean)


def route(call: Call, req: ChatRequest) -> tuple[str, list[Backend], list[Backend]]:
    """The alias and its backends, then the backends to escalate to if the answer is poor (often none)."""
    tiers = call.state.tiers
    alias, reason, strong = req.model, "requested", []
    if alias == "auto":
        auto = call.state.config.auto
        alias, reason = choose_alias(auto, req, call.auth.tenant)
        cascade = auto.cascade
        # A stream cannot be checked before it is sent.
        if cascade and not req.stream and (reason == "default" or alias == cascade.cheap):
            if tiers[cascade.cheap] and tiers[cascade.strong]:
                alias, strong = cascade.cheap, tiers[cascade.strong]
                reason = f"{reason}, cascade to {cascade.strong}"
        if not tiers[alias]:
            # The chosen tier has no provider key configured. Any working tier beats an error.
            usable = next((a for a, backends in tiers.items() if backends), alias)
            alias, reason = usable, f"{reason}, but {alias} has no provider"
    with call.trace.span("route", alias=alias, reason=reason):
        if not tiers[alias]:
            raise GatewayError(503, f"No provider is configured for model: {alias}", "no_backend")
    return alias, tiers[alias], strong


def check_output(call: Call, req: ChatRequest, reply: ChatResult) -> None:
    with call.trace.span("output_check") as attrs:
        reply.text, attrs["redacted"] = guardrails.clean_output(call.state.config.guardrails, reply.text)
        if req.wants_json:
            attrs["valid_json"] = guardrails.valid_json(req, reply.text)
            if not attrs["valid_json"]:
                call.flag("invalid-json")
    call.answer = reply.text


async def hold_budget(
    call: Call, req: ChatRequest, alias: str, backends: list[Backend], strong: list[Backend]
) -> Step | None:
    """Reserve the most this could cost: every stage at the most expensive backend that might answer.

    Returns the recovery step to take, if the user is asking again and the caps and the budget allow one.
    """
    limiter = call.state.limiter
    prompt = estimate_prompt(req.messages, req.response_format)
    plain = worst_cost(backends, prompt, req.max_tokens) + worst_cost(strong, prompt, req.max_tokens)
    with call.trace.span("budget", reserved_usd=plain) as attrs:
        await limiter.check_tokens(call.auth, prompt)
        call.tokens_held = prompt
        if call.recovery and call.recovery.reask:
            call.recovery.base = backends[0]
            if step := await hold_for_step(call, req, alias, backends, plain, attrs):
                return step
        call.hold = await limiter.reserve(call.auth, plain)
    return None


def worst_cost(stage: list[Backend], tokens_in: int, tokens_out: int) -> Decimal:
    return max((cost_usd(b.price, tokens_in, tokens_out) for b in stage), default=Decimal(0))


async def hold_for_step(
    call: Call, req: ChatRequest, alias: str, backends: list[Backend], plain: Decimal, attrs: dict
) -> Step | None:
    """Pick the recovery step and reserve for it. None means: answer in the ordinary way."""
    recovery, check = call.state.recovery, call.recovery

    def may_use(tier: str) -> bool:
        return req.model == "auto" or call.auth.may_use(tier)

    step = check.plan(recovery.cfg, req, alias, call.state.tiers, may_use)
    if not step:
        return None
    total = worst_cost(step.backends + backends, step.prompt_tokens, req.max_tokens)
    total += worst_cost(step.rewriters, step.prompt_tokens, REWRITE_TOKENS)
    if not await recovery.claim(check, total - plain):
        attrs["recovery"] = "conversation cap reached"
        return None
    try:
        call.hold = await call.state.limiter.reserve(call.auth, total)
    except GatewayError as exc:
        if exc.status != 402:
            raise
        # An ordinary answer that fits the budget beats no answer at all.
        await recovery.settle(check, -1, Decimal(0))
        attrs["recovery"] = "over budget"
        return None
    attrs["reserved_usd"] = total
    call.intervene(step.level, step.reason)
    return step


async def rewrite(call: Call, req: ChatRequest, step: Step) -> None:
    """Merge the failed attempts into one request. If that does not work out, only the tier changes."""
    with call.trace.span("rewrite", attempts=len(step.attempts)) as attrs:
        try:
            async with asyncio.timeout(call.state.config.resilience.deadline_s / 3):
                _, reply = await complete(call, rewrite_request(step), step.rewriters)
        except (ProviderError, GatewayError, TimeoutError) as exc:
            attrs["failed"] = type(exc).__name__
        else:
            call.recovery.side_tokens = reply.tokens_in, reply.tokens_out
            if reply.finish_reason == "stop" and reply.text.strip():
                req.messages = [*step.messages, Message(role="user", content=reply.text.strip())]
                return
            attrs["failed"] = "unusable"
    changed_tier = call.recovery.base not in step.backends
    call.intervene(int(changed_tier), f"{step.reason}, rewrite failed")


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
            self.tokens_in = estimate_prompt(self.req.messages, self.req.response_format)
        if self.tokens_out is None:
            self.tokens_out = estimate_tokens(self.text)
        self.call.charge(self.backend, self.tokens_in, self.tokens_out, estimated)

    def on_close(self) -> None:
        self.charge()
        self.call.finish("cancelled", 200, "client_disconnected")


async def stream_body(call: Call, req: ChatRequest, stream: UpstreamStream):
    def chunk(delta: dict) -> str:
        return sse.event(sse.chunk(call.completion_id, req.model, delta))

    try:
        yield chunk({"role": "assistant", "content": ""})
        async for text in stream.deltas():
            yield chunk({"content": text})
        stream.charge()
        # The text has already been sent, so for streams this is a record and not a filter.
        if req.wants_json:
            call.trace.add("output_check", 0, valid_json=guardrails.valid_json(req, stream.text))
        result = ChatResult(stream.text, stream.tokens_in, stream.tokens_out, stream.finish_reason)
        await keep_answer(call, req, stream.backend, result)
        for part in stream_end(call, req, result):
            yield part
    except ProviderError as exc:
        error = as_gateway_error(exc)
        call.state.breakers[stream.backend.provider].failure()
        stream.charge()
        call.finish("error", 200, error.code)
        yield sse.event(error.body())
    finally:
        await stream.events.aclose()


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace_id: UUID
    rating: Literal["up", "down"]


@router.post("/v1/feedback")
async def feedback(body: Feedback, request: Request, auth: Auth = Depends(authenticate)):
    """Rate an answer. Another tenant's trace looks the same as one that does not exist."""
    saved = await request.app.state.db.fetchval(SAVE_FEEDBACK, body.trace_id, auth.tenant_id, body.rating)
    if not saved:
        raise GatewayError(404, "No such trace", "trace_not_found")
    return {"trace_id": str(body.trace_id), "rating": body.rating}
