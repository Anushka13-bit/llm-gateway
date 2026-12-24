"""Semantic cache: answer a question from an earlier answer to the same question in other words.

Similarity alone is not safe. "Celsius to Fahrenheit" and "Fahrenheit to Celsius" score 0.99, so an
entry must also agree on numbers, on opposite words and on word order. See evals/cache.
"""

import asyncio
import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass

from gateway.auth import DB_ERRORS
from gateway.config import Backend, CacheConfig
from gateway.providers.base import ProviderError
from gateway.routing.breaker import CircuitBreaker
from gateway.schemas import ChatRequest, ChatResult

log = logging.getLogger("gateway")

MAX_CHARS = 2000  # Longer prompts differ in details that one vector cannot show.
MAX_TEMPERATURE = 0.3  # Above this the client is asking for variety.
TIME_SENSITIVE = re.compile(
    r"\b(today|tonight|tomorrow|yesterday|now|currently|current|latest|recent|recently|news|weather|"
    r"this (morning|week|month|year)|(stock|share) price|what (time|day|date|month|year) is it|"
    r"what('?s| is) the (time|day|date|month|year))\b",
    re.IGNORECASE,
)
# One word from each pair of opposites is enough to tell "enable" from "disable", and leaves "enable"
# free to match "turn on". A wrong entry here only costs a hit; a missing one can serve a wrong answer.
MARKERS = set(
    "disable off decrease lower stop end remove close save import download uninstall unlock sell block "
    "reject smallest lowest shortest minimum min least worst less after without not no never cannot last "
    "late down below decode decrypt decompress pull disconnect unsubscribe unsafe illegal".split()
)

# The inner SELECT makes Postgres parse the vector once. Without it, a reused plan parses it for every
# row: 610 ms instead of 9 ms with 5,000 entries.
LOOKUP = """
SELECT id, fingerprint, response, model, tokens_in, tokens_out,
  embedding <=> (SELECT $3::text::vector) AS distance
FROM cache_entries
WHERE tenant_id = $1 AND scope = $2 AND evicted_reason IS NULL AND expires_at > now()
ORDER BY distance LIMIT 5
"""
INSERT = """
INSERT INTO cache_entries
  (tenant_id, scope, fingerprint, embedding, response, model, tokens_in, tokens_out, expires_at)
SELECT id, $2::text, $3::text[], $4::text::vector, $5::text, $6::text, $7::int, $8::int,
  now() + make_interval(hours => $9::int)
FROM tenants WHERE id = $1 AND cache_answers  -- it may have been turned off since the request began
ON CONFLICT (tenant_id, scope, (fingerprint[3])) WHERE evicted_reason IS NULL DO UPDATE SET
  fingerprint = EXCLUDED.fingerprint, embedding = EXCLUDED.embedding, response = EXCLUDED.response,
  model = EXCLUDED.model, tokens_in = EXCLUDED.tokens_in, tokens_out = EXCLUDED.tokens_out,
  created_at = now(), expires_at = EXCLUDED.expires_at
"""


# Symbols that change the meaning: "5+3" and "5-3", "C++" and "C#". Not the hyphen inside "well-known".
SYMBOL = r"[+*/\\<>=#%^&|~$€£¥₹×÷−≤≥≠]|(?<![a-z])-|-(?![a-z])|!(?==)"


def plain(text: str) -> str:
    """Lower case, with typographic variants made equal: curly apostrophes, x² and x2."""
    return unicodedata.normalize("NFKC", text).lower().replace("’", "'")


def fingerprint(text: str) -> list[str]:
    """Facts that must match exactly, then hashes of the words and symbols, sorted and in order."""
    words = re.findall(rf"[^\W_]+|{SYMBOL}", plain(text).replace("n't", " not"))
    # Repeats count for numbers and symbols, so "2+2" is not "2+2+2".
    exact = [n for w in words for n in re.findall(rf"\d+|{SYMBOL}", w)]
    facts = sorted({w for w in words if w in MARKERS}) + sorted(exact)
    hashes = [hashlib.sha256(" ".join(w).encode()).hexdigest()[:16] for w in (sorted(words), words)]
    return [" ".join(facts), *hashes]


def compatible(a: list[str], b: list[str]) -> bool:
    same_words, same_order = a[1] == b[1], a[2] == b[2]
    return a[0] == b[0] and (same_order or not same_words)


def skip_reason(req: ChatRequest) -> str | None:
    conversation = [m for m in req.messages if m.role != "system"]
    if len(conversation) != 1 or conversation[0].role != "user":
        return "multi_turn"
    if req.temperature is not None and req.temperature > MAX_TEMPERATURE:
        return "temperature"
    text = conversation[0].content
    if len(text) > MAX_CHARS:
        return "too_long"
    return "time_sensitive" if TIME_SENSITIVE.search(plain(text)) else None


@dataclass
class Slot:
    """Where this request's answer would be stored."""

    scope: str
    fingerprint: list[str]
    vector: str


@dataclass
class Hit:
    entry_id: int
    model: str
    result: ChatResult


class SemanticCache:
    def __init__(self, cfg: CacheConfig, provider, db):
        self.cfg, self.provider, self.db = cfg, provider, db
        # Its own breaker: slow embeddings must not pause chat on the same provider.
        self.breaker = CircuitBreaker(threshold=5, window_s=30, cooldown_s=20)

    def scope(self, req: ChatRequest, alias: str, backends: list[Backend]) -> str:
        """Everything besides the question that shapes the answer."""
        parts = [
            self.cfg.model,
            alias,
            [b.model for b in backends],
            [m.content for m in req.messages if m.role == "system"],
            req.response_format,
            req.max_tokens,
        ]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    async def embed(self, text: str, attrs: dict) -> list[float] | None:
        """Never raises. Without a vector the request carries on as a miss."""
        if not self.breaker.allow():
            attrs["error"] = "embeddings_paused"
            return None
        try:
            async with asyncio.timeout(self.cfg.timeout_s):
                vector = await self.provider.embed(text, self.cfg.model)
        except (ProviderError, TimeoutError) as exc:
            self.breaker.failure()
            attrs["error"] = type(exc).__name__
            log.warning("cache skipped, no embedding: %s", type(exc).__name__)
            return None
        except BaseException:
            self.breaker.release()
            raise
        self.breaker.success()
        return vector

    async def lookup(
        self, tenant_id: int, scope: str, text: str, vector: list[float], attrs: dict
    ) -> tuple[Hit | None, Slot | None]:
        """Never raises. When anything goes wrong the request carries on as a miss."""
        slot = Slot(scope, fingerprint(text), json.dumps(vector))
        try:
            # shortcut: compares with every entry in the scope. Add an HNSW index per vector size
            # when one scope holds more than about 10,000 entries.
            rows = await self.db.fetch(LOOKUP, tenant_id, scope, slot.vector, timeout=self.cfg.timeout_s)
        except (*DB_ERRORS, TimeoutError) as exc:
            attrs["error"] = type(exc).__name__
            log.warning("cache skipped, lookup failed: %s", type(exc).__name__)
            return None, None
        if rows:
            attrs["best_similarity"] = round(1 - rows[0]["distance"], 4)
        for row in rows:
            if 1 - row["distance"] >= self.cfg.threshold and compatible(row["fingerprint"], slot.fingerprint):
                attrs["entry_id"] = row["id"]
                result = ChatResult(row["response"], row["tokens_in"], row["tokens_out"])
                return Hit(row["id"], row["model"], result), slot
        return None, slot

    async def count_hit(self, entry_id: int) -> None:
        await self.db.execute("UPDATE cache_entries SET hit_count = hit_count + 1 WHERE id = $1", entry_id)

    async def evict(self, tenant_id: int, entry_id: int, reason: str) -> bool:
        """Stop serving an entry. True if it was still being served."""
        done = await self.db.execute(
            "UPDATE cache_entries SET evicted_reason = $3 "
            "WHERE id = $1 AND tenant_id = $2 AND evicted_reason IS NULL",
            entry_id,
            tenant_id,
            reason,
            timeout=self.cfg.timeout_s,
        )
        return done == "UPDATE 1"

    async def store(self, tenant_id: int, slot: Slot, model: str, answer: ChatResult) -> int:
        return await self.db.fetchval(
            f"{INSERT} RETURNING id",
            tenant_id,
            slot.scope,
            slot.fingerprint,
            slot.vector,
            answer.text,
            model,
            answer.tokens_in,
            answer.tokens_out,
            self.cfg.ttl_hours,
        )
