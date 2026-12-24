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


class GatewayConfig(Strict):
    providers: dict[str, ProviderConfig]
    models: dict[str, Tier]
    # Sent upstream when the client gives no limit, so cost always has an upper bound.
    default_max_tokens: int = Field(default=4096, gt=0)

    @model_validator(mode="after")
    def backends_exist(self):
        for alias, tier in self.models.items():
            for backend in tier.backends:
                if backend.provider not in self.providers:
                    raise ValueError(f"model '{alias}' uses unknown provider '{backend.provider}'")
        return self


def load_config(path: str) -> GatewayConfig:
    with open(path) as f:
        return GatewayConfig.model_validate(yaml.safe_load(f))
