"""Settings come from the environment, behaviour from a YAML file. Both are validated at startup."""

import os
from decimal import Decimal
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SECRETS = "/run/secrets"


class Settings(BaseSettings):
    # A file such as /run/secrets/admin_token also works, but a value in the environment wins.
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", secrets_dir=SECRETS if os.path.isdir(SECRETS) else None
    )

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


class RecoveryPolicy(Strict):
    """What may be done when a user asks the same thing again. Can differ per tenant."""

    enabled: bool = True
    # 0: skip and evict the cached answer. 1: stronger tier. 2: rewrite the prompt. 3: ask one question back.
    max_level: int = Field(default=2, ge=0, le=3)
    escalate_above: float = 0.5
    rewrite_above: float = 0.7
    # Per conversation. Level 0 is not counted.
    max_interventions: int = Field(default=3, ge=0)
    max_extra_usd: Decimal = Field(default=Decimal("0.25"), ge=0)


class SignalWeights(Strict):
    """How much each sign of a failed answer adds to the score. See evals/recovery/tune.py."""

    similar: float = 0.45
    complaint: float = 0.55
    quick: float = 0.15
    repeat: float = 0.2


class RecoveryConfig(RecoveryPolicy):
    # Weakest tier first. Level 1 moves one step up. The first usable tier does the rewriting.
    ladder: list[str] = Field(min_length=1)
    # Cosine similarity that counts as the same question. Depends on the embedding model of the cache.
    # While it is null, only exact repeats and complaints count.
    similarity: float | None = Field(default=None, gt=0, le=1)
    # Asking again within this many seconds of the answer is a (weak) sign that it was not useful.
    quick_s: float = 60
    # A conversation is forgotten after this long without a message.
    window_s: int = Field(default=600, gt=0)
    weights: SignalWeights = SignalWeights()
    # Tenant name to the settings that differ.
    tenants: dict[str, RecoveryPolicy] = {}

    def policy(self, tenant: str) -> RecoveryPolicy:
        own = self.tenants.get(tenant)
        return self.model_copy(update=own.model_dump(exclude_unset=True)) if own else self


class GatewayConfig(Strict):
    providers: dict[str, ProviderConfig]
    models: dict[str, Tier]
    # Sent upstream when the client gives no limit, so cost always has an upper bound.
    default_max_tokens: int = Field(default=4096, gt=0)
    # Larger requests get a 413. The guardrails read every byte on the event loop, so this also bounds that.
    max_body_bytes: int = Field(default=1_000_000, gt=0)
    resilience: Resilience = Resilience()
    auto: AutoRouting | None = None
    guardrails: Guardrails = Guardrails()
    # Off when missing.
    cache: CacheConfig | None = None
    # Off when missing.
    recovery: RecoveryConfig | None = None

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
        if self.recovery and (unknown := set(self.recovery.ladder) - set(self.models)):
            raise ValueError(f"recovery.ladder uses unknown models: {', '.join(sorted(unknown))}")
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
