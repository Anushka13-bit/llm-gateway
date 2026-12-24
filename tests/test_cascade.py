from decimal import Decimal

import httpx
import pytest

from gateway.routing.cascade import quality_problem
from gateway.schemas import ChatRequest, ChatResult
from tests.conftest import eventually, request_row, seen, sql
from tests.test_limits import settled

CASCADE = {"default": "best", "cascade": {"cheap": "fast", "strong": "best"}}
JSON = {"response_format": {"type": "json_object"}}
# mock-small costs $1/$2 per million tokens, mock-large $10/$20.
CHEAP, STRONG = Decimal("0.00012"), Decimal("0.0012")


@pytest.fixture
def cascaded(make_gateway, make_client, mock):
    mock.put("/control/mock-small", json={"reply": "not json", "tokens_in": 100, "tokens_out": 10})
    mock.put("/control/mock-large", json={"reply": '{"ok": 1}', "tokens_in": 100, "tokens_out": 10})
    return make_client(make_gateway(auto=CASCADE, resilience={"backoff_s": 0.01, "deadline_s": 1}))


def models(mock) -> list[str]:
    return [r["model"] for r in seen(mock)]


def text(response) -> str:
    return response.json()["choices"][0]["message"]["content"]


def cascade_span(response) -> dict:
    trace = request_row(response)["trace_id"]
    return sql(
        "SELECT attributes->>'check' AS check, attributes->>'escalated' AS escalated, "
        "attributes->>'kept_cheap' AS kept FROM spans WHERE trace_id = $1 AND name = 'cascade'",
        trace,
    )[0]


def test_poor_answer_escalates_and_both_calls_are_charged(cascaded, mock):
    response = cascaded.chat(model="auto", max_tokens=20, **JSON)
    assert text(response) == '{"ok": 1}' and models(mock) == ["mock-small", "mock-large"]
    assert response.headers["x-gateway-model"] == "mock-large"
    assert Decimal(response.headers["x-gateway-cost-usd"]) == CHEAP + STRONG
    row = request_row(response)
    assert (row["cost_usd"], row["model_used"], row["tokens_in"]) == (CHEAP + STRONG, "mock-large", 200)
    assert cascade_span(response) == {"check": "invalid_json", "escalated": "true", "kept": None}
    settled(cascaded, CHEAP + STRONG)


def test_good_answer_stays_cheap(cascaded, mock):
    response = cascaded.chat(model="auto")
    assert models(mock) == ["mock-small"] and response.headers["x-gateway-model"] == "mock-small"
    assert cascade_span(response)["escalated"] == "false"
    settled(cascaded, CHEAP)


@pytest.mark.parametrize(
    "trouble", [{"error_rate": 1}, {"error_rate": 1, "error_status": 400}, {"reply": ""}]
)
def test_failed_escalation_returns_the_cheap_answer(cascaded, mock, trouble):
    mock.put("/control/mock-large", json=trouble)
    response = cascaded.chat(model="auto", **JSON)
    assert (response.status_code, text(response)) == (200, "not json")
    row = request_row(response)
    assert row["model_used"] == response.headers["x-gateway-model"] == "mock-small"
    assert cascade_span(response)["kept"]
    settled(cascaded, row["cost_usd"])


def test_slow_escalation_returns_the_cheap_answer(cascaded, mock):
    mock.put("/control/mock-large", json={"latency_ms": 1800})
    response = cascaded.chat(model="auto", **JSON)
    assert (response.status_code, text(response)) == (200, "not json")
    settled(cascaded, CHEAP)


def test_dead_cheap_tier_goes_straight_to_the_strong_one(cascaded, mock):
    mock.put("/control/mock-small", json={"error_rate": 1})
    assert text(cascaded.chat(model="auto", **JSON)) == '{"ok": 1}'
    settled(cascaded, STRONG)


def test_all_tiers_dead_leaves_no_reservation(cascaded, mock):
    for model in ("mock-small", "mock-large"):
        mock.put(f"/control/{model}", json={"error_rate": 1})
    assert cascaded.chat(model="auto").status_code == 502
    settled(cascaded, Decimal(0))


def test_reservation_covers_both_calls(cascaded, mock):
    # 100 output tokens cost up to $0.0002 on the cheap tier and $0.002 on the strong one.
    sql("UPDATE tenants SET daily_budget_usd = 0.0021 WHERE id = $1", cascaded.key["tenant_id"])
    assert cascaded.chat("hi", model="auto", max_tokens=100).status_code == 402
    assert seen(mock) == []
    assert cascaded.chat("hi", model="best", max_tokens=100).status_code == 200


def test_client_leaving_during_escalation_still_settles(cascaded, mock):
    mock.put(
        "/control/mock-large", json={"latency_ms": 500, "reply": "{}", "tokens_in": 100, "tokens_out": 10}
    )
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]} | JSON

    with pytest.raises(httpx.TimeoutException):
        cascaded.post("/v1/chat/completions", json=body, timeout=0.25)
    query = "SELECT cost_usd FROM requests WHERE tenant_id = $1"
    row = eventually(lambda: sql(query, cascaded.key["tenant_id"]))[0]
    assert row["cost_usd"] >= CHEAP
    settled(cascaded, row["cost_usd"])


def test_streams_are_routed_by_rules_and_never_cascade(cascaded, mock):
    response = cascaded.chat(model="auto", stream=True, **JSON)
    assert response.status_code == 200 and models(mock) == ["mock-large"]


def test_named_tiers_never_cascade(cascaded, mock):
    assert text(cascaded.chat(model="fast", **JSON)) == "not json" and models(mock) == ["mock-small"]


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("Paris.", None),
        ("  ", "empty"),
        ("I don’t know the answer to that.", "unsure"),
        ("I'm not sure, but it may be Paris.", "unsure"),
        ("If you do not know the port, run lsof.", None),
    ],
)
def test_quality_check(answer, problem):
    req = ChatRequest(model="auto", messages=[{"role": "user", "content": "q"}])
    assert quality_problem(req, ChatResult(answer, 1, 1)) == problem
    assert quality_problem(req, ChatResult("", 1, 1, "content_filter")) is None
