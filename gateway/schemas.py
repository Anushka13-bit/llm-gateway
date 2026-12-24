from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from gateway.errors import GatewayError


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def drop_nulls(cls, data: Any):
        # Clients replay SDK objects that carry unset fields as null. Null means "not given".
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


class Message(_Request):
    role: Literal["system", "user", "assistant"]
    content: str

    @field_validator("role", mode="before")
    @classmethod
    def developer_is_system(cls, value):
        return "system" if value == "developer" else value

    @field_validator("content", mode="before")
    @classmethod
    def join_text_parts(cls, value):
        if not isinstance(value, list):
            return value
        if not all(isinstance(p, dict) and p.get("type") == "text" for p in value):
            raise ValueError("only text content is supported")
        return "".join(p.get("text", "") for p in value)


class StreamOptions(_Request):
    include_usage: bool = False


class ChatRequest(_Request):
    model: str = Field(max_length=200)
    messages: list[Message] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    stream: bool = False
    stream_options: StreamOptions = StreamOptions()
    response_format: dict | None = None
    user: str | None = None

    @field_validator("model")
    @classmethod
    def no_nul(cls, value):
        # Postgres cannot store it, and the request would go unlogged.
        if "\0" in value:
            raise ValueError("must not contain a NUL character")
        return value

    @field_validator("response_format")
    @classmethod
    def known_format(cls, value):
        # A bad format must fail here. Inside an adapter it would look like a broken provider, and a few
        # of those would pause that provider for every tenant.
        if value is None:
            return value
        if value.get("type") not in ("text", "json_object", "json_schema"):
            raise ValueError("type must be text, json_object or json_schema")
        if value["type"] == "json_schema":
            spec = value.get("json_schema")
            if not isinstance(spec, dict) or not isinstance(spec.get("schema") or {}, dict):
                raise ValueError("json_schema must be an object, and so must its schema")
        return value

    @model_validator(mode="after")
    def one_token_limit(self):
        self.max_tokens = self.max_completion_tokens or self.max_tokens
        self.max_completion_tokens = None
        return self

    @property
    def wants_json(self) -> bool:
        return (self.response_format or {}).get("type") in ("json_object", "json_schema")


def parse_chat_request(raw: bytes) -> ChatRequest:
    try:
        return ChatRequest.model_validate_json(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first["loc"]) or "body"
        if first["type"] == "extra_forbidden":
            message = f"Unsupported field: {field}"
        else:
            message = f"Invalid request at {field}: {first['msg']}"
        raise GatewayError(400, message, "invalid_request") from None


@dataclass
class ChatResult:
    text: str
    tokens_in: int
    tokens_out: int
    finish_reason: str = "stop"


@dataclass
class StreamEvent:
    delta: str = ""
    tokens_in: int | None = None
    tokens_out: int | None = None
    finish_reason: str | None = None
