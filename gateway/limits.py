"""Rate limits and budgets. All shared state is in Redis, and every check-and-update is one Lua script."""

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from gateway.auth import Auth
from gateway.errors import GatewayError

log = logging.getLogger("gateway")

# Whole nano-dollars: one token of a $0.10-per-million model is 100 of them, so nothing rounds away.
NANO = Decimal(1_000_000_000)
ALERT_AT = Decimal("0.8")

# Uses the Redis clock, so gateways with different clocks still agree.
# With force=1 it always takes, and may leave a debt that has to refill first.
TAKE = """
local capacity, cost, force = tonumber(ARGV[1]), tonumber(ARGV[2]), ARGV[3] == '1'
local rate = capacity / 60000
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local data = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = math.min(capacity, (tonumber(data[1]) or capacity) + (now - (tonumber(data[2]) or now)) * rate)
local wait = 0
if tokens >= cost or force then
  tokens = math.min(capacity, tokens - cost)
else
  wait = math.ceil((cost - tokens) / rate)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', now)
redis.call('PEXPIRE', KEYS[1], math.ceil((capacity - tokens) / rate) + 1000)
return wait
"""

RESERVE = """
local amount = tonumber(ARGV[1])
for i = 1, 2 do
  if tonumber(redis.call('GET', KEYS[i]) or 0) + amount > tonumber(ARGV[i + 1]) then return i end
end
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('INCRBY', KEYS[2], ARGV[1])
redis.call('EXPIRE', KEYS[1], 3 * 86400)
redis.call('EXPIRE', KEYS[2], 40 * 86400)
return 0
"""

# Returns, per period, 1 the first time spending reaches the alert line.
SETTLE = """
local alerts = {}
for i = 1, 2 do
  local total = redis.call('INCRBY', KEYS[i], ARGV[1])
  alerts[i] = 0
  if total >= tonumber(ARGV[i + 1]) and total > 0 then
    if redis.call('SET', KEYS[i] .. ':alerted', 1, 'NX', 'EX', 40 * 86400) then alerts[i] = 1 end
  end
end
return alerts
"""


@dataclass
class Reservation:
    # The keys are kept, so a request that runs past midnight settles on the day it was reserved.
    keys: list[str]
    nano: int


def to_nano(usd: Decimal) -> int:
    return int((usd * NANO).to_integral_value(ROUND_CEILING))


class Limiter:
    # shortcut: a gateway killed mid-request leaves its reservation counted until the period ends.
    # That errs towards spending less. Add expiring reservations if crashes become common.
    def __init__(self, url: str):
        self.redis = redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=1,
            socket_connect_timeout=1,
            retry=Retry(NoBackoff(), 1),
        )
        self._take = self.redis.register_script(TAKE)
        self._reserve = self.redis.register_script(RESERVE)
        self._settle = self.redis.register_script(SETTLE)

    async def close(self) -> None:
        await self.redis.aclose()

    async def _check(self, key: str, per_minute: int, cost: int, what: str) -> None:
        try:
            wait_ms = await self._take(keys=[key], args=[per_minute, min(cost, per_minute), 0])
        except RedisError as exc:
            log.warning("rate limit skipped, Redis is unavailable: %s", type(exc).__name__)
            return
        if wait_ms:
            seconds = math.ceil(wait_ms / 1000)
            raise GatewayError(
                429,
                f"Rate limit reached: {per_minute} {what} per minute. Try again in {seconds}s",
                "rate_limited",
                {"Retry-After": str(seconds)},
            )

    async def check_requests(self, auth: Auth) -> None:
        await self._check(f"rpm:{auth.key_id}", auth.rpm_limit, 1, "requests")

    async def check_tokens(self, auth: Auth, estimate: int) -> None:
        await self._check(f"tpm:{auth.key_id}", auth.tpm_limit, estimate, "tokens")

    async def correct_tokens(self, auth: Auth, difference: int) -> None:
        """Replace an estimate with real usage. A positive difference may put the key in debt."""
        try:
            await self._take(keys=[f"tpm:{auth.key_id}"], args=[auth.tpm_limit, difference, 1])
        except RedisError as exc:
            log.warning("token limit not corrected, Redis is unavailable: %s", type(exc).__name__)

    async def reserve(self, auth: Auth, usd: Decimal) -> Reservation:
        now = datetime.now(UTC)
        base = f"budget:{auth.tenant_id}"
        hold = Reservation([f"{base}:day:{now:%Y%m%d}", f"{base}:month:{now:%Y%m}"], to_nano(usd))
        limits = [to_nano(auth.daily_budget_usd), to_nano(auth.monthly_budget_usd)]
        try:
            blocked = await self._reserve(keys=hold.keys, args=[hold.nano, *limits])
        except RedisError as exc:
            # Fail closed: unlimited spending is the thing budgets exist to prevent.
            raise GatewayError(503, "Cannot check the budget right now", "budget_unavailable") from exc
        if blocked:
            period = ("daily", "monthly")[blocked - 1]
            message = (
                f"The {period} budget cannot cover this request, which could cost up to ${usd:.6f}. "
                "Lower max_tokens or ask for a larger budget."
            )
            raise GatewayError(402, message, "budget_exceeded")
        return hold

    async def settle(self, auth: Auth, hold: Reservation, actual_usd: Decimal) -> None:
        lines = [to_nano(b * ALERT_AT) for b in (auth.daily_budget_usd, auth.monthly_budget_usd)]
        try:
            alerts = await self._settle(keys=hold.keys, args=[to_nano(actual_usd) - hold.nano, *lines])
        except RedisError:
            log.error("budget not settled for tenant %s: %s", auth.tenant_id, actual_usd)
            return
        for period, alert in zip(("daily", "monthly"), alerts, strict=True):
            if alert:
                log.warning("BUDGET ALERT tenant %s has used 80%% of its %s budget", auth.tenant, period)
