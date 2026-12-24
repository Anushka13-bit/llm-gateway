import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta


class Trace:
    """The spans of one request. Each request owns its own, so concurrent requests never mix."""

    def __init__(self):
        self.spans: list[dict] = []
        self.open: list[int] = []

    @contextmanager
    def span(self, name: str, **attributes):
        """Yields the attributes, so the caller can record its decision while the span is open."""
        span = {
            "seq": len(self.spans),
            "parent_seq": self.open[-1] if self.open else None,
            "name": name,
            "start_ts": datetime.now(UTC),
            "started": time.perf_counter(),
            "attributes": attributes,
        }
        self.spans.append(span)
        self.open.append(span["seq"])
        try:
            yield attributes
        except Exception as exc:
            # Only the type: a message could contain prompt text.
            attributes.setdefault("error", type(exc).__name__)
            raise
        finally:
            span["duration_ms"] = self._elapsed(span)
            self.open.remove(span["seq"])

    def add(self, name: str, duration_ms: float, **attributes) -> None:
        """Record something that has already happened."""
        start = datetime.now(UTC) - timedelta(milliseconds=duration_ms)
        self.spans.append(
            {
                "seq": len(self.spans),
                "parent_seq": None,
                "name": name,
                "start_ts": start,
                "duration_ms": duration_ms,
                "attributes": attributes,
            }
        )

    @staticmethod
    def _elapsed(span: dict) -> float:
        # A span still open (the client left mid-stream) counts up to now.
        if "duration_ms" in span:
            return span["duration_ms"]
        return (time.perf_counter() - span["started"]) * 1000

    def total_ms(self, name: str) -> float | None:
        durations = [self._elapsed(s) for s in self.spans if s["name"] == name]
        return sum(durations) if durations else None

    def rows(self, trace_id) -> list[tuple]:
        return [
            (
                trace_id,
                s["seq"],
                s["parent_seq"],
                s["name"],
                s["start_ts"],
                self._elapsed(s),
                json.dumps(s["attributes"], default=str),
            )
            for s in self.spans
        ]
