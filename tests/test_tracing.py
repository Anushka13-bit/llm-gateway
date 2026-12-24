import json
from decimal import Decimal

import httpx
import pytest

from dashboard import build as dashboard
from gateway.config import Price
from gateway.cost import cost_usd
from gateway.tracing import Trace
from tests.conftest import ADMIN_TOKEN, eventually, request_row, sql


@pytest.fixture
def admin(gateway):
    with httpx.Client(base_url=gateway, headers={"X-Admin-Token": ADMIN_TOKEN}) as c:
        yield c


def get_trace(admin, response) -> dict:
    request_row(response)
    return admin.get(f"/admin/traces/{response.headers['x-trace-id']}").json()


def test_cost_has_no_float_rounding():
    price = Price(input="0.10", output="0.50")
    assert cost_usd(price, 1_000_001, 3) == Decimal("0.1000016")


def test_nested_spans_record_their_parent():
    trace = Trace()
    with trace.span("outer"):
        with trace.span("inner"):
            pass
    with trace.span("next"):
        pass
    assert [(s["name"], s["parent_seq"]) for s in trace.spans] == [
        ("outer", None),
        ("inner", 0),
        ("next", None),
    ]


def test_span_errors_keep_only_the_type():
    trace = Trace()
    with pytest.raises(ValueError):
        with trace.span("x"):
            raise ValueError("secret prompt")
    assert trace.spans[0]["attributes"] == {"error": "ValueError"}


def test_cost_header_equals_logged_cost_and_hand_calculation(client, mock):
    mock.put("/control/mock-large", json={"tokens_in": 1000, "tokens_out": 500})
    response = client.chat(model="best")
    # 1000 * $10/M + 500 * $20/M
    assert Decimal(response.headers["x-gateway-cost-usd"]) == Decimal("0.02")
    assert request_row(response)["cost_usd"] == Decimal("0.02")
    assert response.headers["x-gateway-model"] == "mock-large"


def test_streaming_logs_cost_but_sends_no_header(client, mock):
    mock.put("/control/mock-large", json={"tokens_in": 1000, "tokens_out": 500})
    response = client.chat(model="best", stream=True)
    assert "x-gateway-cost-usd" not in response.headers
    row = request_row(response)
    assert row["cost_usd"] == Decimal("0.02") and not row["usage_estimated"]


def test_cancelled_stream_cost_is_estimated(client, mock):
    mock.put("/control/mock-large", json={"reply": "word " * 200, "chunk_ms": 20})
    body = {"model": "best", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    with client.stream("POST", "/v1/chat/completions", json=body) as response:
        for _, line in zip(range(12), response.iter_lines(), strict=False):
            assert line is not None
    row = request_row(response)
    assert row["status"] == "cancelled" and row["usage_estimated"] and row["cost_usd"] > 0


@pytest.mark.parametrize("stream", [False, True])
def test_trace_shows_each_stage(client, admin, stream):
    trace = get_trace(admin, client.chat(stream=stream))
    assert [s["name"] for s in trace["spans"]] == ["auth", "route", "provider_call"]
    assert all(s["duration_ms"] > 0 for s in trace["spans"])
    assert trace["request"]["status"] == "ok"


def test_rejected_requests_have_a_trace(client, admin):
    assert get_trace(admin, client.chat(tools=[]))["spans"][0]["name"] == "auth"


def test_admin_needs_the_token(gateway, admin):
    for path in ("/admin/requests", "/admin/traces/00000000-0000-0000-0000-000000000000"):
        assert httpx.get(gateway + path).status_code == 401
        assert httpx.get(gateway + path, headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert admin.get("/admin/traces/00000000-0000-0000-0000-000000000000").status_code == 404
    assert admin.get("/admin/traces/not-a-uuid").status_code == 400


def test_admin_request_filters(client, admin):
    client.chat()
    client.chat(model="nope")
    tenant = client.key["tenant_id"]
    find = lambda **q: admin.get("/admin/requests", params={"tenant_id": tenant} | q).json()["requests"]  # noqa: E731
    eventually(lambda: len(find()) == 2)
    assert [r["model_requested"] for r in find(status="ok")] == ["fast"]
    assert len(find(limit=1)) == 1


def test_dashboard_file_is_current_and_every_query_runs():
    assert json.loads(dashboard.OUT.read_text()) == dashboard.build()
    for title, _, _, _, query in dashboard.PANELS:
        query = query.replace("$__timeFilter(created_at)", "created_at > now() - interval '1 hour'")
        query = query.replace(
            "$__timeGroupAlias(created_at, $__interval)", "date_trunc('minute', created_at) AS \"time\""
        )
        assert "$__" not in query, title
        sql(query)
