import time


class CircuitBreaker:
    """Stops calling a provider that keeps failing, then lets one probe through to see if it is back.

    Every allow() that returns True must be followed by exactly one of success(), failure() or release().
    State is per gateway process: each instance finds out for itself.
    """

    def __init__(self, threshold: int, window_s: float, cooldown_s: float):
        self.threshold, self.window_s, self.cooldown_s = threshold, window_s, cooldown_s
        self.failures: list[float] = []
        self.opened_at: float | None = None
        self.probing = False

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        if self.probing or time.monotonic() - self.opened_at < self.cooldown_s:
            return False
        self.probing = True
        return True

    def success(self) -> None:
        self.failures.clear()
        self.opened_at, self.probing = None, False

    def failure(self) -> None:
        now = time.monotonic()
        self.failures = [t for t in self.failures if now - t < self.window_s] + [now]
        if self.probing or (self.opened_at is None and len(self.failures) >= self.threshold):
            self.opened_at, self.probing = now, False

    def release(self) -> None:
        """The attempt said nothing about the provider's health, for example the client went away."""
        self.probing = False
