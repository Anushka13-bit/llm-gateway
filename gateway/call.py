import json
import time
import uuid
from decimal import Decimal

from gateway.auth import Auth
from gateway.cache import Slot
from gateway.config import Backend
from gateway.cost import cost_usd
from gateway.guardrails import redact
from gateway.limits import Reservation
from gateway.recovery import KINDS, Check
from gateway.schemas import Message
from gateway.tracing import Trace

COLUMNS = (
    "trace_id tenant_id key_id model_requested model_used backend tokens_in tokens_out usage_estimated "
    "cost_usd latency_ms upstream_ms status http_status stream cache_status session_id intervention error"
).split()
INSERT_REQUEST = (
    f"INSERT INTO requests ({', '.join(COLUMNS)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(COLUMNS) + 1))})"
)
INSERT_SPAN = """
INSERT INTO spans (trace_id, seq, parent_seq, name, start_ts, duration_ms, attributes)
VALUES ($1, $2, $3, $4, $5, $6, $7::text::jsonb)
"""
INSERT_PAYLOAD = """
INSERT INTO request_payloads (trace_id, tenant_id, messages, response, expires_at)
VALUES ($1, $2, $3::text::jsonb, $4, now() + make_interval(days => $5))
"""


class Call:
    """One client request: what we know about it, and the promise that it is logged exactly once."""

    def __init__(self, state, auth: Auth, started: float):
        self.state, self.auth, self.started = state, auth, started
        self.trace_id = uuid.uuid4()
        self.trace = Trace()
        self.trace.add("auth", (time.perf_counter() - started) * 1000, tenant=auth.tenant)
        self.cost = Decimal(0)
        self.tokens_in = self.tokens_out = 0
        self.row = {
            "usage_estimated": False,
            "stream": False,
            "cache_status": "none",
            "intervention": "none",
        }
        self.headers = {"X-Trace-Id": str(self.trace_id)}
        self.finished = False
        self.hold: Reservation | None = None
        self.tokens_held = 0
        self.prompt: str | None = None
        self.answer = ""
        self.cache_slot: Slot | None = None
        self.recovery: Check | None = None
        self.tier: str | None = None  # the alias that answered

    @property
    def completion_id(self) -> str:
        return f"chatcmpl-{self.trace_id.hex}"

    def flag(self, name: str) -> None:
        flags = self.headers.get("X-Gateway-Flags")
        self.headers["X-Gateway-Flags"] = f"{flags}, {name}" if flags else name

    def intervene(self, level: int, reason: str) -> None:
        """Note what is done differently because the user is asking again. The last call wins."""
        self.recovery.level, self.recovery.reason = level, reason
        self.row["intervention"] = self.headers["X-Gateway-Intervention"] = KINDS[level]
        self.trace.add("intervention", 0, level=level, type=KINDS[level], reason=reason)

    def keep_prompt(self, messages: list[Message], redacted: bool) -> None:
        """Remember the prompt if the tenant's storage setting asks for this version of it."""
        if self.auth.prompt_storage == ("redacted" if redacted else "full"):
            # Postgres cannot store NUL, and one bad row would lose the request's log entry too.
            self.prompt = json.dumps(
                [m.model_dump() | {"content": m.content.replace("\0", "")} for m in messages]
            )

    def charge(self, backend: Backend, tokens_in: int, tokens_out: int, estimated: bool = False) -> None:
        """Add the cost of one upstream answer. A request can have several."""
        self.cost += cost_usd(backend.price, tokens_in, tokens_out)
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.row["usage_estimated"] = self.row["usage_estimated"] or estimated

    def finish(self, status: str, http_status: int, error: str | None = None) -> None:
        """Synchronous on purpose: it must work when the client has gone and awaiting is not safe."""
        if self.finished:
            return
        self.finished = True
        self.row |= {
            "trace_id": self.trace_id,
            "tenant_id": self.auth.tenant_id,
            "key_id": self.auth.key_id,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": self.cost,
            "latency_ms": (time.perf_counter() - self.started) * 1000,
            "upstream_ms": self.trace.total_ms("provider_call"),
            "status": status,
            "http_status": http_status,
            "error": error,
        }
        spawn = self.state.background.spawn
        spawn(self.save(self.trace.rows(self.trace_id)))
        # Every exit path comes through here, so a reservation is always settled to what was really
        # spent. That is zero if no provider answered.
        if self.hold:
            spawn(self.state.limiter.settle(self.auth, self.hold, self.cost))
        if self.tokens_held:
            used = self.tokens_in + self.tokens_out
            spawn(self.state.limiter.correct_tokens(self.auth, used - self.tokens_held))
        if self.recovery:
            recovery, answered = self.state.recovery, status in ("ok", "cancelled")
            if status == "cancelled":
                # The user may have stopped a bad answer to ask again.
                spawn(recovery.remember(self.recovery, self.trace_id, self.tier, None))
            spawn(recovery.save(self, self.recovery, answered))

    async def save(self, spans: list[tuple]) -> None:
        async with self.state.db.acquire() as conn, conn.transaction():
            await conn.execute(INSERT_REQUEST, *(self.row.get(c) for c in COLUMNS))
            await conn.executemany(INSERT_SPAN, spans)
            if self.prompt:
                answer = self.answer.replace("\0", "")
                if self.auth.prompt_storage != "full":
                    answer = redact(answer)[0]
                await conn.execute(
                    INSERT_PAYLOAD,
                    self.trace_id,
                    self.auth.tenant_id,
                    self.prompt,
                    answer,
                    self.auth.retention_days,
                )
