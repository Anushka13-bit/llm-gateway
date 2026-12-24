"""Try the cheap tier first, and pay for the strong one only when the cheap answer is visibly poor."""

import asyncio
import re

from gateway import guardrails
from gateway.config import Backend
from gateway.errors import GatewayError
from gateway.providers.base import ProviderError
from gateway.routing.router import complete
from gateway.schemas import ChatRequest, ChatResult

UNSURE = re.compile(
    r"\bI(?:'m| am) (?:not sure|not certain|unable to answer|unsure)|"
    r"\bI (?:do not|don't|cannot|can't) (?:know|answer|determine)\b|"
    r"\bI (?:do not|don't) have (?:enough|sufficient) (?:information|context)\b",
    re.IGNORECASE,
)


def quality_problem(req: ChatRequest, reply: ChatResult) -> str | None:
    """Why this answer should not be used, or None.

    shortcut: catches only answers that are visibly unusable, never a confident wrong one. Add a judge
    model here if the eval numbers show that matters.
    """
    if reply.finish_reason == "content_filter":
        return None  # A refusal is a decision. Do not shop around for another one.
    if not reply.text.strip():
        return "empty"
    if req.wants_json:
        return None if guardrails.valid_json(req, reply.text) else "invalid_json"
    return "unsure" if UNSURE.search(reply.text.replace("’", "'")[:300]) else None


async def escalate(
    call, req: ChatRequest, strong: list[Backend], backend: Backend, reply: ChatResult, deadline: float
) -> tuple[Backend, ChatResult]:
    """Check the cheap answer and replace it if it is poor. If the strong tier fails, keep the cheap one."""
    with call.trace.span("cascade", check=quality_problem(req, reply) or "passed", escalated=False) as attrs:
        if attrs["check"] == "passed":
            return backend, reply
        attrs["escalated"] = True
        try:
            async with asyncio.timeout_at(deadline):
                better, second = await complete(call, req, strong)
            if second.text.strip() or not reply.text.strip():
                return better, second
            attrs["kept_cheap"] = "empty"
        except (ProviderError, GatewayError, TimeoutError) as exc:
            attrs["kept_cheap"] = type(exc).__name__
        call.row |= {"model_used": backend.model, "backend": backend.provider}
        call.cache_slot = None  # Good enough to return, not good enough to repeat.
        return backend, reply
