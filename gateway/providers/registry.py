import logging
import os

from gateway.config import Backend, GatewayConfig
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.base import Provider
from gateway.providers.openai_compat import OpenAICompatProvider

log = logging.getLogger("gateway")
KINDS = {"openai_compat": OpenAICompatProvider, "anthropic": AnthropicProvider}


def build_providers(config: GatewayConfig) -> dict[str, Provider]:
    providers = {}
    for name, cfg in config.providers.items():
        key = os.getenv(cfg.api_key_env, "") if cfg.api_key_env else ""
        if cfg.api_key_env and not key:
            log.warning("provider %s is off: %s is not set", name, cfg.api_key_env)
            continue
        providers[name] = KINDS[cfg.type](cfg, key)
    return providers


def usable_tiers(config: GatewayConfig, providers: dict[str, Provider]) -> dict[str, list[Backend]]:
    """Each alias with only the backends that are switched on. The list may be empty."""
    return {
        alias: [b for b in tier.backends if b.provider in providers] for alias, tier in config.models.items()
    }
