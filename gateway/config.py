"""Settings come from the environment, behaviour from a YAML file. Both are validated at startup."""

from decimal import Decimal
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://gateway:gateway@localhost:5544/gateway"
    redis_url: str = "redis://localhost:6380/0"
    config_path: str = "configs/gateway.yaml"
    admin_token: str

    @field_validator("admin_token")
    @classmethod
    def strong_admin_token(cls, value: str) -> str:
        if len(value) < 16 or value.startswith("change-me"):
            raise ValueError("ADMIN_TOKEN must be set to a private value of at least 16 characters")
        return value


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProviderConfig(Strict):
    type: Literal["openai_compat", "anthropic"]
    base_url: str
    # Name of the environment variable that holds the key. If it is empty, the provider is switched off.
    api_key_env: str | None = None
    timeout_s: float = 60
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"


class Price(Strict):
    """USD per million tokens."""

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)


class Backend(Strict):
    provider: str
    model: str
    price: Price


class Tier(Strict):
    backends: list[Backend] = Field(min_length=1)


class Rule(Strict):
    """Matches when every condition given is true."""

    max_prompt_tokens: int | None = None
    keywords_any: list[str] = []
    use: str


class Cascade(Strict):
    cheap: str
    strong: str


class AutoRouting(Strict):
    rules: list[Rule] = []
    default: str
    # For requests that are not streamed and that no rule sends to another tier: answer with the cheap
    # tier, and ask the strong one only if that answer fails a check. Off when missing.
    cascade: Cascade | None = None
    # Tenant name to alias. Wins over the rules.
    tenants: dict[str, str] = {}


class Resilience(Strict):
    attempts: int = Field(default=2, ge=1)
    backoff_s: float = 0.2
    # Total time to get an answer (or the first streamed text) across all retries and backends.
    deadline_s: float = 60
    breaker_threshold: int = 5
    breaker_window_s: float = 30
    breaker_cooldown_s: float = 20


class Guardrails(Strict):
    pii: Literal["redact", "block", "off"] = "redact"
    injection: Literal["flag", "block", "off"] = "flag"
    injection_threshold: float = 0.5
    # Off by default: redacting answers breaks legitimate ones, such as a support address.
    output_pii: Literal["redact", "off"] = "off"


class CacheConfig(Strict):
    # Any openai_compat provider that serves /embeddings.
    provider: str
    model: str
    # Depends on the embedding model. Choose it with: python -m evals.cache.tune
    threshold: float = Field(gt=0, le=1)
    ttl_hours: int = Field(default=24, gt=0)
    timeout_s: float = 0.5


class GatewayConfig(Strict):
    providers: dict[str, ProviderConfig]
    models: dict[str, Tier]
    # Sent upstream when the client gives no limit, so cost always has an upper bound.
    default_max_tokens: int = Field(default=4096, gt=0)
    resilience: Resilience = Resilience()
    auto: AutoRouting | None = None
    guardrails: Guardrails = Guardrails()
    # Off when missing.
    cache: CacheConfig | None = None

    @model_validator(mode="after")
    def backends_exist(self):
        for alias, tier in self.models.items():
            for backend in tier.backends:
                if backend.provider not in self.providers:
                    raise ValueError(f"model '{alias}' uses unknown provider '{backend.provider}'")
        if self.auto:
            targets = {self.auto.default, *(r.use for r in self.auto.rules), *self.auto.tenants.values()}
            if self.auto.cascade:
                targets |= {self.auto.cascade.cheap, self.auto.cascade.strong}
            if unknown := targets - set(self.models):
                raise ValueError(f"auto routing uses unknown models: {', '.join(sorted(unknown))}")
        if self.cache:
            source = self.providers.get(self.cache.provider)
            if source is None or source.type != "openai_compat":
                raise ValueError("cache.provider must name an openai_compat provider")
        if "auto" in self.models:
            raise ValueError("'auto' is reserved for routing")
        return self


def load_config(path: str) -> GatewayConfig:
    with open(path) as f:
        return GatewayConfig.model_validate(yaml.safe_load(f))
