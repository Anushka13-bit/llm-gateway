"""Regression tests from the v1.0 security pass."""

import json
import socket
import time

import pytest

from gateway.guardrails import valid_json
from gateway.schemas import ChatRequest
from tests.conftest import backend, request_row, seen, sql

DRAFT_7 = "http://json-schema.org/draft-07/schema#"


def json_schema(schema) -> dict:
    return {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}


def test_oversized_body_is_refused_and_logged(make_gateway, make_client, mock):
    client = make_client(make_gateway(max_body_bytes=2000))
    assert client.chat("x" * 1000).status_code == 200
    too_big = json.dumps({"model": "fast", "messages": [{"role": "user", "content": "x" * 3000}]}).encode()
    for body in (too_big, iter([too_big])):  # with a Content-Length, and chunked without one
        response = client.post("/v1/chat/completions", content=body)
        assert response.status_code == 413
    query = "SELECT status, http_status, error FROM requests WHERE tenant_id = $1 AND http_status <> 200"
    time.sleep(0.5)
    rows = sql(query, client.key["tenant_id"])
    assert rows == [{"status": "rejected", "http_status": 413, "error": "request_too_large"}] * 2
    assert len(seen(mock)) == 1


def test_leaving_during_the_upload_is_not_a_server_error(gateway, make_key):
    key = make_key()
    host, port = gateway.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port))) as sock:
        head = f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {key['api_key']}\r\n"
        sock.sendall(f"{head}Content-Length: 100\r\n\r\n{{".encode())
        time.sleep(0.5)
    time.sleep(0.5)
    rows = sql("SELECT status, error FROM requests WHERE tenant_id = $1", key["tenant_id"])
    assert rows == [{"status": "cancelled", "error": "client_disconnected"}]


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "json_schema"},
        {"type": "xml"},
        {},
        json_schema("x"),
        {"type": "json_schema", "json_schema": 1},
    ],
)
def test_bad_response_format_cannot_pause_a_provider(make_gateway, make_client, mock_url, mock, bad):
    # The Claude adapter reads the schema, so a missing one used to count as a provider failure.
    provider = {"type": "anthropic", "base_url": mock_url}
    url = make_gateway(
        providers={"claude": provider}, models={"fast": {"backends": [backend("m", provider="claude")]}}
    )
    response = make_client(url).chat(response_format=bad)
    assert response.status_code == 400
    assert "response_format" in response.json()["error"]["message"]


@pytest.mark.parametrize("wrap", [{}, {"$schema": DRAFT_7}, {"allOf": [{"$schema": DRAFT_7}]}])
def test_expensive_schema_cannot_hang_the_gateway(wrap):
    levels = {f"a{n}": {"allOf": [{"$ref": f"#/$defs/a{n + 1}"}] * 2} for n in range(60)}
    schema = wrap | {"$defs": levels | {"a60": {"type": "integer"}}, "$ref": "#/$defs/a0"}
    req = ChatRequest(
        model="m", messages=[{"role": "user", "content": "x"}], response_format=json_schema(schema)
    )
    started = time.perf_counter()
    assert valid_json(req, "1") is True
    assert time.perf_counter() - started < 2


def test_deeply_nested_answer_is_invalid_json():
    req = ChatRequest(model="m", messages=[{"role": "user", "content": "x"}], response_format=json_schema({}))
    assert valid_json(req, "[" * 100_000) is False


def test_nul_characters_do_not_lose_the_log(client, mock):
    sql("UPDATE tenants SET prompt_storage = 'full' WHERE id = $1", client.key["tenant_id"])
    mock.put("/control/mock-small", json={"reply": "an\0swer"})
    trace = request_row(client.chat("se\0cret"))["trace_id"]
    stored = sql("SELECT messages::text AS m, response FROM request_payloads WHERE trace_id = $1", trace)[0]
    assert "secret" in stored["m"] and stored["response"] == "answer"
    assert client.chat(model="fa\0st").status_code == 400
    assert client.chat(model="m" * 1000).status_code == 400


def test_schema_counts_towards_the_reservation(client, mock):
    sql("UPDATE tenants SET daily_budget_usd = 0.001 WHERE id = $1", client.key["tenant_id"])
    assert client.chat(max_tokens=1).status_code == 200
    big = json_schema({"description": "x" * 10_000})  # over 3,000 tokens at $1 per million
    assert client.chat(max_tokens=1, response_format=big).status_code == 402


def test_admin_values_that_do_not_fit_are_a_400(admin):
    assert admin.post("/admin/keys", json={"tenant": "x", "rpm_limit": 2**40}).status_code == 400
    assert admin.post("/admin/keys", json={"tenant": "a\0b"}).status_code == 400
    assert admin.get("/admin/requests", params={"tenant_id": 2**40}).status_code == 400
