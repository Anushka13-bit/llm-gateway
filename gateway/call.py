import time
import uuid

from gateway.auth import Auth

COLUMNS = (
    "trace_id tenant_id key_id model_requested model_used backend tokens_in tokens_out usage_estimated "
    "cost_usd latency_ms upstream_ms status http_status stream cache_status session_id intervention error"
).split()
INSERT = (
    f"INSERT INTO requests ({', '.join(COLUMNS)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(COLUMNS) + 1))})"
)
DEFAULTS = {
    "usage_estimated": False,
    "cost_usd": 0,
    "stream": False,
    "cache_status": "none",
    "intervention": "none",
}


class Call:
    """One client request: what we know about it, and the promise that it is logged exactly once."""

    def __init__(self, state, auth: Auth):
        self.state, self.auth = state, auth
        self.trace_id = uuid.uuid4()
        self.started = time.perf_counter()
        self.row = DEFAULTS | {"trace_id": self.trace_id, "tenant_id": auth.tenant_id, "key_id": auth.key_id}
        self.headers = {"X-Trace-Id": str(self.trace_id)}
        self.finished = False

    @property
    def completion_id(self) -> str:
        return f"chatcmpl-{self.trace_id.hex}"

    def finish(self, status: str, http_status: int, error: str | None = None) -> None:
        """Synchronous on purpose: it must work when the client has gone and awaiting is not safe."""
        if self.finished:
            return
        self.finished = True
        latency_ms = (time.perf_counter() - self.started) * 1000
        self.row |= {"status": status, "http_status": http_status, "error": error, "latency_ms": latency_ms}
        self.state.background.spawn(self.state.db.execute(INSERT, *(self.row.get(c) for c in COLUMNS)))
