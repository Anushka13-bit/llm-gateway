import json
import secrets
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from gateway.auth import create_key
from gateway.errors import GatewayError


async def require_admin(request: Request) -> None:
    given = request.headers.get("x-admin-token", "").encode()
    if not secrets.compare_digest(given, request.app.state.settings.admin_token.encode()):
        raise GatewayError(401, "Admin token required", "admin_token_required")


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])

# Open to anyone, because it holds no data: the page asks for the token and calls the endpoints below.
page = APIRouter()
EXPLORER = (Path(__file__).parent / "explorer.html").read_text()
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@page.get("/admin/explorer")
async def explorer():
    return HTMLResponse(EXPLORER, headers=PAGE_HEADERS)


@router.get("/requests")
async def list_requests(
    request: Request,
    tenant_id: int | None = None,
    status: str | None = None,
    model: str | None = None,
    before: datetime | None = None,
    limit: int = Query(50, ge=1, le=500),
):
    rows = await request.app.state.db.fetch(
        """
        SELECT r.*, t.name AS tenant FROM requests r JOIN tenants t ON t.id = r.tenant_id
        WHERE ($1::int IS NULL OR r.tenant_id = $1) AND ($2::text IS NULL OR r.status = $2)
          AND ($3::text IS NULL OR $3 IN (r.model_requested, r.model_used))
          AND ($4::timestamptz IS NULL OR r.created_at < $4)
        ORDER BY r.created_at DESC LIMIT $5
        """,
        tenant_id,
        status,
        model,
        before,
        limit,
    )
    return {"requests": [dict(r) for r in rows]}


@router.get("/traces/{trace_id}")
async def get_trace(trace_id: UUID, request: Request):
    db = request.app.state.db
    row = await db.fetchrow("SELECT * FROM requests WHERE trace_id = $1", trace_id)
    if row is None:
        raise GatewayError(404, "No such trace", "trace_not_found")
    spans = await db.fetch(
        "SELECT seq, parent_seq, name, start_ts, duration_ms, attributes FROM spans "
        "WHERE trace_id = $1 ORDER BY seq",
        trace_id,
    )
    return {
        "request": dict(row),
        "spans": [dict(s) | {"attributes": json.loads(s["attributes"])} for s in spans],
    }


@router.get("/models")
async def list_models(request: Request):
    """The models behind each alias, counting only backends that are switched on."""
    state = request.app.state
    models = {alias: [b.model for b in tier] for alias, tier in state.tiers.items()}
    if auto := state.config.auto:
        targets = {auto.default, *(r.use for r in auto.rules), *auto.tenants.values()}
        models["auto"] = sorted({m for t in targets for m in models[t]})
    return {"models": models}


class NewKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant: str = Field(min_length=1, max_length=100)
    rpm_limit: int = Field(60, gt=0)
    tpm_limit: int = Field(100_000, gt=0)
    allowed_models: list[str] | None = None


@router.post("/keys", status_code=201)
async def new_key(body: NewKey, request: Request):
    unknown = set(body.allowed_models or []) - set(request.app.state.tiers)
    if unknown:
        raise GatewayError(400, f"Unknown models: {', '.join(sorted(unknown))}", "unknown_model")
    return await create_key(request.app.state.db, **body.model_dump())


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: int, request: Request):
    """Takes effect with the next request. The row stays, because logged requests point to it."""
    row = await request.app.state.db.fetchrow(
        "UPDATE api_keys SET revoked_at = COALESCE(revoked_at, now()) WHERE id = $1 "
        "RETURNING id AS key_id, tenant_id, revoked_at",
        key_id,
    )
    if row is None:
        raise GatewayError(404, "No such key", "key_not_found")
    return dict(row)


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_usd: Decimal = Field(ge=0, max_digits=12, decimal_places=6)
    monthly_usd: Decimal = Field(ge=0, max_digits=12, decimal_places=6)


@router.put("/budgets/{tenant_id}")
async def set_budget(tenant_id: int, body: Budget, request: Request):
    row = await request.app.state.db.fetchrow(
        "UPDATE tenants SET daily_budget_usd = $2, monthly_budget_usd = $3 WHERE id = $1 "
        "RETURNING id AS tenant_id, name, daily_budget_usd, monthly_budget_usd",
        tenant_id,
        body.daily_usd,
        body.monthly_usd,
    )
    if row is None:
        raise GatewayError(404, "No such tenant", "tenant_not_found")
    return dict(row)


class Storage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_storage: Literal["none", "redacted", "full"]
    retention_days: int = Field(30, gt=0, le=3650)
    # Left as it is when missing, so changing the other settings cannot turn caching back on.
    cache_answers: bool | None = None


@router.put("/storage/{tenant_id}")
async def set_storage(tenant_id: int, body: Storage, request: Request):
    async with request.app.state.db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "UPDATE tenants SET prompt_storage = $2, retention_days = $3, "
            "cache_answers = COALESCE($4, cache_answers) WHERE id = $1 "
            "RETURNING id AS tenant_id, name, prompt_storage, retention_days, cache_answers",
            tenant_id,
            body.prompt_storage,
            body.retention_days,
            body.cache_answers,
        )
        if body.cache_answers is False:
            await conn.execute("DELETE FROM cache_entries WHERE tenant_id = $1", tenant_id)
    if row is None:
        raise GatewayError(404, "No such tenant", "tenant_not_found")
    return dict(row)


@router.get("/frustration")
async def frustration(request: Request, hours: int = Query(24, ge=1, le=8760), tenant_id: int | None = None):
    """How often users had to ask again, what was done about it, and whether it helped."""

    async def rows(query: str) -> list[dict]:
        since = "created_at > now() - make_interval(hours => $1) AND ($2::int IS NULL OR tenant_id = $2)"
        return [dict(r) for r in await request.app.state.db.fetch(query.format(since), hours, tenant_id)]

    return {
        "tenants": await rows(
            "SELECT tenant_id, count(*) AS turns, count(DISTINCT session_id) AS conversations, "
            "count(*) FILTER (WHERE reask) AS reasks, avg(reask::int)::float AS reask_rate "
            "FROM (SELECT *, EXISTS (SELECT 1 FROM turn_signals s WHERE s.trace_id = r.trace_id) AS reask "
            "FROM requests r WHERE session_id IS NOT NULL AND {}) t GROUP BY 1 ORDER BY reasks DESC"
        ),
        "interventions": await rows(
            "SELECT tenant_id, level, type, outcome, count(*) AS count, "
            "sum(extra_cost_usd) AS extra_cost_usd "
            "FROM interventions WHERE {} GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 4"
        ),
        "feedback": await rows(
            "SELECT tenant_id, rating, count(*) AS count FROM feedback WHERE {} GROUP BY 1, 2 ORDER BY 1, 2"
        ),
    }
