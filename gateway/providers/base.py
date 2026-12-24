import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

import httpx

from gateway.schemas import ChatRequest, ChatResult, StreamEvent


class ProviderError(Exception):
    """A failed upstream call.

    retryable: the same backend may work in a moment (429, 5xx, timeout).
    client_fault: the request itself is bad, so no other backend is worth trying.
    Neither: this backend cannot serve us (bad credentials, unknown model); try the next one.
    """

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.retryable = status == 429 or status >= 500
        self.client_fault = status in (400, 413, 422)


@asynccontextmanager
async def upstream_errors():
    try:
        yield
    except httpx.TimeoutException:
        raise ProviderError(504, "provider timed out") from None
    except httpx.TransportError as exc:
        raise ProviderError(502, f"provider connection failed ({type(exc).__name__})") from None
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise ProviderError(502, "provider sent a response we could not read") from None


def check_status(response: httpx.Response) -> None:
    # The provider's body may echo the prompt, so only its status is kept.
    if response.status_code != 200:
        raise ProviderError(response.status_code, f"provider returned HTTP {response.status_code}")


class Provider(Protocol):
    async def complete(self, req: ChatRequest, model: str) -> ChatResult: ...

    def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamEvent]: ...

    async def close(self) -> None: ...
