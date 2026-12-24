"""Run with: uvicorn gateway.main:create_app --factory"""

import asyncio
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI

from gateway import admin, chat
from gateway.background import Background
from gateway.cache import SemanticCache
from gateway.cleanup import clean_forever
from gateway.config import GatewayConfig, Settings, load_config
from gateway.errors import install_error_handlers
from gateway.limits import Limiter
from gateway.providers.registry import build_providers, usable_tiers
from gateway.recovery import Recovery
from gateway.routing.breaker import CircuitBreaker


async def no_reset(_conn) -> None:
    """asyncpg still rolls back an open transaction. Nothing here uses session state such as LISTEN, SET or
    advisory locks, so its full reset is only an extra round trip, and auth has to wait for it."""


def create_app(settings: Settings | None = None, config: GatewayConfig | None = None) -> FastAPI:
    settings = settings or Settings()
    config = config or load_config(settings.config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = app.state
        state.settings, state.config = settings, config
        state.db = await asyncpg.create_pool(settings.database_url, min_size=2, max_size=20, reset=no_reset)
        state.limiter = Limiter(settings.redis_url)
        state.background = Background()
        state.providers = build_providers(config)
        state.tiers = usable_tiers(config, state.providers)
        r = config.resilience
        state.breakers = {
            name: CircuitBreaker(r.breaker_threshold, r.breaker_window_s, r.breaker_cooldown_s)
            for name in state.providers
        }
        cache_provider = config.cache and state.providers.get(config.cache.provider)
        state.cache = SemanticCache(config.cache, cache_provider, state.db) if cache_provider else None
        state.recovery = (
            Recovery(config.recovery, state.limiter, state.db, state.cache) if config.recovery else None
        )
        cleaner = asyncio.create_task(clean_forever(state.db))
        yield
        cleaner.cancel()
        await state.background.drain()
        for provider in state.providers.values():
            await provider.close()
        await state.limiter.close()
        await state.db.close()

    app = FastAPI(
        title="LLM Gateway",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        max_body_size=config.max_body_bytes,
    )
    install_error_handlers(app)
    app.include_router(chat.router)
    app.include_router(admin.router)
    app.include_router(admin.page)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app
