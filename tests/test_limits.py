import itertools
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import pytest
import redis

from tests.conftest import REDIS_URL, eventually, request_row, sql

DEAD_REDIS = "redis://127.0.0.1:1/0"
store = redis.Redis.from_url(REDIS_URL, decode_responses=True)


def spent(client) -> Decimal:
    key = store.keys(f"budget:{client.key['tenant_id']}:day:????????")
    return Decimal(store.get(key[0])) / 10**9 if key else Decimal(0)


def set_budget(client, usd: str) -> None:
    sql("UPDATE tenants SET daily_budget_usd = $2 WHERE id = $1", client.key["tenant_id"], Decimal(usd))


def settled(client, expected: Decimal) -> None:
    eventually(lambda: spent(client) == expected)


def parallel(n: int, call) -> list:
    with ThreadPoolExecutor(50) as pool:
        return list(pool.map(lambda _: call(), range(n)))


def test_rate_limit_is_atomic(gateway, make_client, mock):
    client = make_client(gateway, rpm_limit=10)
    responses = parallel(100, client.chat)
    passed = [r for r in responses if r.status_code == 200]
    assert 10 <= len(passed) <= 12  # the bucket holds 10 and refills one every 6 seconds
    blocked = next(r for r in responses if r.status_code == 429)
    assert 1 <= int(blocked.headers["retry-after"]) <= 6
    assert request_row(blocked)["status"] == "rejected"


def test_parallel_requests_cannot_exceed_the_budget(gateway, make_client, mock):
    client = make_client(gateway, rpm_limit=10_000)
    # Each call costs 1000 * $10/M + 100 * $20/M = $0.012, and reserves less than that up front.
    mock.put("/control/mock-large", json={"tokens_in": 1000, "tokens_out": 100})
    set_budget(client, "0.05")
    prompt = "x" * 3000
    responses = parallel(40, lambda: client.chat(prompt, model="best", max_tokens=100))
    passed = sum(r.status_code == 200 for r in responses)
    assert {r.status_code for r in responses} == {200, 402}
    assert 1 <= passed <= 4
    settled(client, passed * Decimal("0.012"))
    rejected = next(r for r in responses if r.status_code == 402)
    assert request_row(rejected)["error"] == "budget_exceeded"


def test_redis_spend_equals_postgres_spend(client, mock):
    for n in range(5):
        mock.put("/control/mock-small", json={"tokens_in": 7 + n, "tokens_out": 3})
        client.chat(stream=n % 2 == 0)
    tenant = client.key["tenant_id"]
    query = "SELECT count(*) AS n, sum(cost_usd) AS total FROM requests WHERE tenant_id = $1"
    row = eventually(lambda: (r := sql(query, tenant)[0])["n"] == 5 and r)
    assert row["total"] > 0
    settled(client, row["total"])


@pytest.mark.parametrize("stream", [False, True])
def test_provider_error_releases_the_reservation(client, mock, stream):
    mock.put("/control/mock-large", json={"error_rate": 1})
    assert client.chat(model="best", stream=stream).status_code == 502
    settled(client, Decimal(0))


def test_cancelled_stream_settles_to_its_estimate(client, mock):
    mock.put("/control/mock-large", json={"reply": "word " * 200, "chunk_ms": 20})
    body = {"model": "best", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    with client.stream("POST", "/v1/chat/completions", json=body) as response:
        next(response.iter_lines())
    row = request_row(response)
    assert row["status"] == "cancelled"
    settled(client, row["cost_usd"])


def test_token_limit_uses_real_usage(gateway, make_client, mock):
    client = make_client(gateway, tpm_limit=1000)
    mock.put("/control/mock-small", json={"tokens_in": 1500, "tokens_out": 500})
    first = client.chat("short")  # the estimate fits, the real usage is twice the limit
    assert first.status_code == 200
    request_row(first)
    blocked = eventually(lambda: (r := client.chat("short")).status_code == 429 and r)
    assert "tokens per minute" in blocked.json()["error"]["message"]
    assert int(blocked.headers["retry-after"]) > 30


def test_without_redis_limits_open_and_budgets_close(make_gateway, make_client, mock, caplog):
    client = make_client(make_gateway(redis_url=DEAD_REDIS))
    response = client.chat()
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "budget_unavailable"
    assert "rate limit skipped" in caplog.text
    assert mock.get("/control").json()["requests"] == []


def test_one_alert_at_80_percent(client, mock, caplog):
    mock.put("/control/mock-large", json={"tokens_in": 1000, "tokens_out": 0})  # $0.01 a call
    set_budget(client, "0.05")
    tenant = client.key["tenant_id"]
    alerts = lambda: caplog.text.count("BUDGET ALERT")  # noqa: E731
    for n in range(1, 6):
        client.chat(model="best", max_tokens=1)
        settled(client, n * Decimal("0.01"))
        if n == 3:
            assert alerts() == 0
    eventually(lambda: alerts() == 1)
    assert store.exists(*store.keys(f"budget:{tenant}:day:*:alerted"))


def test_admin_creates_a_working_key(gateway, admin, mock, make_client):
    created = admin.post("/admin/keys", json={"tenant": "team-x", "allowed_models": ["fast"]})
    assert created.status_code == 201
    client = make_client(gateway)
    client.headers["Authorization"] = f"Bearer {created.json()['api_key']}"
    assert client.chat().status_code == 200
    assert admin.post("/admin/keys", json={"tenant": "x", "allowed_models": ["zzz"]}).status_code == 400


def test_revoked_key_stops_working_at_once(client, admin, gateway):
    path = f"/admin/keys/{client.key['key_id']}"
    assert client.chat().status_code == 200
    first = admin.delete(path)
    assert first.status_code == 200 and client.chat().status_code == 401
    assert admin.delete(path).json() == first.json()  # revoking again keeps the first date
    assert admin.delete("/admin/keys/999999999").status_code == 404
    assert httpx.delete(f"{gateway}/admin/keys/1").status_code == 401


def test_budget_change_applies_at_once(client, admin):
    path = f"/admin/budgets/{client.key['tenant_id']}"
    assert admin.put(path, json={"daily_usd": 0, "monthly_usd": 0}).status_code == 200
    assert client.chat().status_code == 402
    assert admin.put(path, json={"daily_usd": 1, "monthly_usd": 1}).status_code == 200
    assert client.chat().status_code == 200
    for bad in ({"daily_usd": -1, "monthly_usd": 1}, {"daily_usd": "x", "monthly_usd": 1}, {}):
        assert admin.put(path, json=bad).status_code == 400
    assert admin.put("/admin/budgets/999999", json={"daily_usd": 1, "monthly_usd": 1}).status_code == 404


def test_limits_hold_across_two_gateways(make_gateway, make_client, mock):
    """Two gateways that share only Redis and Postgres must act as one."""
    first, second = make_gateway(), make_gateway()

    def pair(**options):
        a = make_client(first, **options)
        b = make_client(second)
        b.headers["Authorization"] = a.headers["Authorization"]
        turns = itertools.cycle([a, b])
        return a, lambda **fields: next(turns).chat(**fields)

    _, ask = pair(rpm_limit=10)
    codes = [r.status_code for r in parallel(100, ask)]
    assert 10 <= codes.count(200) <= 12 and set(codes) == {200, 429}

    client, ask = pair(rpm_limit=10_000)
    mock.put("/control/mock-large", json={"tokens_in": 1000, "tokens_out": 100})  # $0.012 a call
    set_budget(client, "0.05")
    responses = parallel(40, lambda: ask(content="x" * 3000, model="best", max_tokens=100))
    passed = sum(r.status_code == 200 for r in responses)
    assert {r.status_code for r in responses} == {200, 402} and 1 <= passed <= 4
    settled(client, passed * Decimal("0.012"))
