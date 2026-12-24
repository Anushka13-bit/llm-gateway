import os
from collections.abc import AsyncIterator
from typing import Protocol

from gateway.config import GatewayConfig, ProviderConfig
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


class Provider(Protocol):
    async def complete(self, req: ChatRequest, model: str) -> ChatResult: ...

    def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamEvent]: ...

    async def close(self) -> None: ...


def api_key(cfg: ProviderConfig) -> str:
    return os.getenv(cfg.api_key_env, "") if cfg.api_key_env else ""


def build_providers(config: GatewayConfig) -> dict[str, Provider]:
    from gateway.providers.openai_compat import OpenAICompatProvider

    kinds = {"openai_compat": OpenAICompatProvider}
    return {
        name: kinds[cfg.type](cfg, api_key(cfg))
        for name, cfg in config.providers.items()
        if not cfg.api_key_env or api_key(cfg)
    }
