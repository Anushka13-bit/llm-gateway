"""Run with: uvicorn gateway.main:create_app --factory"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from gateway import chat
from gateway.config import GatewayConfig, Settings, load_config
from gateway.errors import install_error_handlers
from gateway.providers.base import build_providers


def create_app(settings: Settings | None = None, config: GatewayConfig | None = None) -> FastAPI:
    settings = settings or Settings()
    config = config or load_config(settings.config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings, app.state.config = settings, config
        app.state.providers = build_providers(config)
        yield
        for provider in app.state.providers.values():
            await provider.close()

    app = FastAPI(title="LLM Gateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    install_error_handlers(app)
    app.include_router(chat.router)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app
