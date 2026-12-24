"""Traffic for scripts/load.py, which starts everything. Not meant to be run alone."""

import json
import os
import random
import time

from locust import FastHttpUser, constant, constant_throughput, events, task

WARMUP_S = 3
RATE = float(os.environ["LOAD_RATE"])  # requests per second for each user, 0 for as fast as possible
KEY = os.environ["LOAD_KEY"]
MODEL = os.environ["LOAD_MODEL"]
started = time.perf_counter()
times: list[float] = []
failures: dict[str, int] = {}


@events.request.add_listener
def record(response_time, exception, **_):
    if time.perf_counter() - started < WARMUP_S:
        return
    if exception:
        failures[str(exception)] = failures.get(str(exception), 0) + 1
    else:
        times.append(response_time)


@events.quitting.add_listener
def save(**_):
    seconds = time.perf_counter() - started - WARMUP_S
    with open(os.environ["LOAD_OUT"], "w") as f:
        json.dump({"times": times, "failures": failures, "seconds": seconds}, f)


class App(FastHttpUser):
    """One connection per user, kept open for the whole run."""

    wait_time = constant_throughput(RATE) if RATE else constant(0)
    default_headers = {"Authorization": f"Bearer {KEY}"}

    @task
    def ask(self):
        # Every question is new, so every cache lookup is a miss.
        text = f"Explain item {random.getrandbits(60)} of the parts list to a new colleague, in plain words."
        body = {"model": MODEL, "max_tokens": 200, "messages": [{"role": "user", "content": text}]}
        self.client.post("/chat/completions", json=body, name="chat")
