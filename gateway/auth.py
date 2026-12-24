import hashlib
import secrets
import time
from dataclasses import dataclass
from decimal import Decimal

import asyncpg
from fastapi import Request

from gateway.errors import GatewayError

KEY_PREFIX = "gw-"
DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError)


def hash_key(raw: str) -> str:
    # Keys are 256 random bits, so a fast hash is enough. Slow hashes are for guessable passwords.
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class Auth:
    key_id: int
    tenant_id: int
    tenant: str
    rpm_limit: int
    tpm_limit: int
    allowed_models: list[str] | None
    daily_budget_usd: Decimal
    monthly_budget_usd: Decimal
    prompt_storage: str
    retention_days: int
    cache_answers: bool

    def may_use(self, alias: str) -> bool:
        return self.allowed_models is None or alias in self.allowed_models


LOOKUP = """
SELECT k.id AS key_id, k.tenant_id, t.name AS tenant, k.rpm_limit, k.tpm_limit, k.allowed_models,
  t.daily_budget_usd, t.monthly_budget_usd, t.prompt_storage, t.retention_days, t.cache_answers
FROM api_keys k JOIN tenants t ON t.id = k.tenant_id
WHERE k.key_hash = $1 AND k.revoked_at IS NULL
"""


async def authenticate(request: Request) -> Auth:
    request.state.started = time.perf_counter()
    scheme, _, raw = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not raw:
        raise GatewayError(401, "Missing API key. Send 'Authorization: Bearer gw-...'", "missing_api_key")
    try:
        row = await request.app.state.db.fetchrow(LOOKUP, hash_key(raw.strip()), timeout=5)
    except DB_ERRORS as exc:
        raise GatewayError(503, "Cannot check API keys right now", "auth_unavailable") from exc
    if row is None:
        raise GatewayError(401, "Invalid API key", "invalid_api_key")
    return Auth(**row)


async def create_key(
    db, tenant: str, rpm_limit: int = 60, tpm_limit: int = 100_000, allowed_models: list[str] | None = None
) -> dict:
    """Create the tenant if needed and a key for it. The raw key is returned once and never stored."""
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    row = await db.fetchrow(
        """
        WITH t AS (
          INSERT INTO tenants (name) VALUES ($1)
          ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id
        )
        INSERT INTO api_keys (tenant_id, key_hash, key_prefix, rpm_limit, tpm_limit, allowed_models)
        SELECT id, $2, $3, $4, $5, $6 FROM t RETURNING id AS key_id, tenant_id
        """,
        tenant,
        hash_key(raw),
        raw[:8],
        rpm_limit,
        tpm_limit,
        allowed_models,
    )
    return dict(row) | {"api_key": raw}
