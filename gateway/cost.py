import json
from decimal import Decimal

from gateway.config import Price
from gateway.schemas import Message

MILLION = Decimal(1_000_000)


def cost_usd(price: Price, tokens_in: int, tokens_out: int) -> Decimal:
    return (tokens_in * price.input + tokens_out * price.output) / MILLION


def estimate_tokens(text: str) -> int:
    # shortcut: 3 bytes per token, which errs high for English on every current tokenizer.
    # Real usage replaces it as soon as the provider reports it. Use provider token counting if budgets drift.
    return len(text.encode()) // 3 + 1


def estimate_prompt(messages: list[Message], response_format: dict | None = None) -> int:
    schema = estimate_tokens(json.dumps(response_format)) if response_format else 0  # billed as input
    return sum(estimate_tokens(m.content) + 4 for m in messages) + schema
