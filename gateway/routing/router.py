import asyncio
import random
import re
from collections.abc import Awaitable, Callable

from gateway.config import AutoRouting, Backend, Rule
from gateway.cost import estimate_prompt
from gateway.errors import GatewayError
from gateway.providers.base import ProviderError
from gateway.schemas import ChatRequest


async def first_success[T](
    call, backends: list[Backend], attempt: Callable[[Backend, int], Awaitable[T]]
) -> tuple[Backend, T]:
    """Try each backend in order, retrying where that can help. Raises the last failure."""
    cfg = call.state.config.resilience
    last: ProviderError | None = None
    for backend in backends:
        breaker = call.state.breakers[backend.provider]
        for n in range(cfg.attempts):
            if not breaker.allow():
                with call.trace.span("skip_backend", provider=backend.provider, reason="circuit_open"):
                    break
            try:
                result = await attempt(backend, n)
            except ProviderError as exc:
                if exc.client_fault:
                    # The provider answered, so it is healthy. The request is what is wrong.
                    breaker.success()
                    raise
                last = exc
                if not exc.retryable:
                    breaker.release()
                    break
                breaker.failure()
                if n + 1 < cfg.attempts:
                    with call.trace.span("backoff", provider=backend.provider):
                        await asyncio.sleep(cfg.backoff_s * 2**n * random.uniform(0.75, 1.25))
            except BaseException:
                breaker.release()
                raise
            else:
                breaker.success()
                return backend, result
    if last is None:
        raise GatewayError(503, "Every provider for this model is paused after failures", "circuit_open")
    raise last


def _matches(rule: Rule, text: str, tokens: int) -> bool:
    if rule.max_prompt_tokens is not None and tokens > rule.max_prompt_tokens:
        return False
    return not rule.keywords_any or any(
        re.search(rf"\b{re.escape(k)}\b", text, re.IGNORECASE) for k in rule.keywords_any
    )


def choose_alias(auto: AutoRouting, req: ChatRequest, tenant: str) -> tuple[str, str]:
    """Pick the tier for an `auto` request. Returns the alias and the reason, which goes in the trace."""
    if tenant in auto.tenants:
        return auto.tenants[tenant], "tenant policy"
    text = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
    tokens = estimate_prompt(req.messages)
    for n, rule in enumerate(auto.rules, 1):
        if _matches(rule, text, tokens):
            return rule.use, f"rule {n}"
    return auto.default, "default"
