import time

import pytest
from pydantic import ValidationError

from gateway.config import AutoRouting, GatewayConfig
from gateway.routing.breaker import CircuitBreaker
from gateway.routing.router import choose_alias
from gateway.schemas import ChatRequest
from tests.conftest import backend, base_config, request_row, seen, sql

FAST_FALLBACK = {
    "fast": {"backends": [backend("primary", "flaky"), backend("secondary")]},
    "solo": {"backends": [backend("primary", "flaky")]},
}


@pytest.fixture
def start(make_gateway, make_client, mock, mock_url):
    """A client for a gateway where `fast` has a primary and a secondary provider."""

    def make(models=FAST_FALLBACK, **resilience):
        providers = base_config(mock_url)["providers"]
        providers["flaky"] = providers["mock"]
        settings = {"backoff_s": 0.01, "breaker_cooldown_s": 0.3} | resilience
        return make_client(
            make_gateway(providers=providers, models=models, resilience=settings), rpm_limit=10_000
        )

    return make


def spans(response) -> list[dict]:
    row = request_row(response)
    return sql(
        "SELECT name, attributes::text AS attrs FROM spans WHERE trace_id = $1 ORDER BY seq", row["trace_id"]
    )


def calls(mock, model: str) -> int:
    return sum(r["model"] == model for r in seen(mock))


@pytest.mark.parametrize("stream", [False, True])
def test_falls_back_and_shows_failed_attempts(start, mock, stream):
    mock.put("/control/primary", json={"error_rate": 1})
    response = start().chat(stream=stream)
    assert response.status_code == 200
    assert response.headers["x-gateway-model"] == "secondary"
    assert request_row(response)["model_used"] == "secondary"
    names = [s["name"] for s in spans(response) if s["name"] != "output_check"]
    assert names[-4:] == ["provider_call", "backoff", "provider_call", "provider_call"]


def test_bad_request_is_not_retried_or_counted(start, mock):
    client = start()
    mock.put("/control/primary", json={"error_rate": 1, "error_status": 400})
    for _ in range(6):
        assert client.chat().status_code == 400
    assert calls(mock, "primary") == 6 and calls(mock, "secondary") == 0


def test_bad_credentials_fall_back_without_retry(start, mock):
    mock.put("/control/primary", json={"error_rate": 1, "error_status": 401})
    assert start().chat().status_code == 200
    assert calls(mock, "primary") == 1


def test_breaker_opens_and_recovers(start, mock):
    client = start()
    mock.put("/control/primary", json={"error_rate": 1})
    for _ in range(3):
        assert client.chat().status_code == 200
    assert calls(mock, "primary") == 5
    response = client.chat()
    assert calls(mock, "primary") == 5
    assert any(s["name"] == "skip_backend" and "circuit_open" in s["attrs"] for s in spans(response))
    mock.put("/control/primary", json={})
    time.sleep(0.35)
    assert client.chat().headers["x-gateway-model"] == "primary"


def test_all_breakers_open_is_503(start, mock):
    client = start(breaker_threshold=1, breaker_cooldown_s=30)
    mock.put("/control/primary", json={"error_rate": 1})
    assert client.chat(model="solo").status_code == 502
    response = client.chat(model="solo")
    assert (response.status_code, response.json()["error"]["code"]) == (503, "circuit_open")


@pytest.mark.parametrize("stream", [False, True])
def test_deadline(start, mock, stream):
    client = start(deadline_s=0.3)
    mock.put("/control/primary", json={"latency_ms": 1500})
    started = time.monotonic()
    response = client.chat(stream=stream)
    assert response.status_code == 504 and time.monotonic() - started < 1
    assert request_row(response)["error"] == "deadline_exceeded"


def test_reservation_covers_the_priciest_backend(start, mock):
    pricey = backend("secondary", price={"input": 1000, "output": 1000})
    client = start(models={"fast": {"backends": [backend("primary", "flaky"), pricey]}})
    sql("UPDATE tenants SET daily_budget_usd = 0.01 WHERE id = $1", client.key["tenant_id"])
    assert client.chat(max_tokens=100).status_code == 402


@pytest.mark.parametrize("outcome", ["release", "success", "failure"])
def test_probe_never_gets_stuck(outcome):
    breaker = CircuitBreaker(threshold=1, window_s=30, cooldown_s=0.01)
    breaker.failure()
    assert not breaker.allow()
    time.sleep(0.02)
    assert breaker.allow() and not breaker.allow()  # exactly one probe
    getattr(breaker, outcome)()
    time.sleep(0.02)
    assert breaker.allow()


AUTO = AutoRouting.model_validate(
    {
        "rules": [
            {"keywords_any": ["debug", "step by step"], "use": "best"},
            {"keywords_any": ["extract"], "max_prompt_tokens": 100, "use": "fast"},
        ],
        "default": "balanced",
        "tenants": {"vip": "best"},
    }
)


@pytest.mark.parametrize(
    ("prompt", "tenant", "expected"),
    [
        ("Extract the date from: due 4 May", "a", ("fast", "rule 2")),
        ("Please DEBUG this function", "a", ("best", "rule 1")),
        ("Extract the names: " + "x " * 400, "a", ("balanced", "default")),
        ("What is a debugger?", "a", ("balanced", "default")),
        ("hello", "vip", ("best", "tenant policy")),
    ],
)
def test_auto_rules(prompt, tenant, expected):
    req = ChatRequest(model="auto", messages=[{"role": "user", "content": prompt}])
    assert choose_alias(AUTO, req, tenant) == expected


def test_auto_decision_is_in_the_trace(make_gateway, make_client, mock):
    auto = {"rules": [{"keywords_any": ["debug"], "use": "best"}], "default": "off"}
    client = make_client(make_gateway(auto=auto))
    response = client.chat("debug this", model="auto")
    assert response.headers["x-gateway-model"] == "mock-large"
    assert any(s["name"] == "route" and "rule 1" in s["attrs"] for s in spans(response))
    # The default tier has no provider key, so a working tier is used instead.
    assert client.chat("hello", model="auto").headers["x-gateway-model"] == "mock-small"
    assert "auto" in [m["id"] for m in client.get("/v1/models").json()["data"]]


def test_auto_must_point_at_real_models(mock_url):
    with pytest.raises(ValidationError, match="unknown models: nope"):
        GatewayConfig.model_validate(base_config(mock_url) | {"auto": {"default": "nope"}})
