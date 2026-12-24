import openai
import pytest

from gateway.config import GatewayConfig, Settings
from gateway.main import create_app
from scripts.live import LiveServer
from tests.conftest import (
    ADMIN_TOKEN,
    DATABASE_URL,
    REDIS_URL,
    base_config,
    eventually,
    request_row,
    seen,
    sql,
)

HELLO = [{"role": "user", "content": "hello there"}]


@pytest.fixture
def sdk(client):
    return openai.OpenAI(base_url=f"{client.base_url}/v1", api_key=client.key["api_key"], max_retries=0)


def test_normal_response(sdk):
    response = sdk.chat.completions.create(model="fast", messages=HELLO)
    assert response.choices[0].message.content == "Mock answer to: hello there"
    assert response.choices[0].finish_reason == "stop"
    assert response.usage.prompt_tokens == 2


def test_streaming_response(sdk):
    options = {"include_usage": True}
    chunks = list(
        sdk.chat.completions.create(model="fast", messages=HELLO, stream=True, stream_options=options)
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == "Mock answer to: hello there"
    assert chunks[-1].usage.completion_tokens == 5


def test_text_parts_are_joined(client, mock):
    client.chat([{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}])
    assert seen(mock)[-1]["messages"] == [{"role": "user", "content": "hello"}]


def test_sdk_parses_errors(sdk):
    with pytest.raises(openai.BadRequestError, match="Unsupported field: tools"):
        sdk.chat.completions.create(model="fast", messages=HELLO, tools=[])


@pytest.mark.parametrize(
    ("fields", "status", "expected"),
    [
        ({"tools": []}, 400, "Unsupported field: tools"),
        ({"messages": []}, 400, "messages"),
        ({"content": [{"type": "image_url"}]}, 400, "only text"),
        ({"model": "nope"}, 400, "Unknown model"),
        ({"model": "off"}, 503, "No provider is configured"),
        ({"model": "dead"}, 502, "Upstream failure"),
        ({"model": "dead", "stream": True}, 502, "Upstream failure"),
    ],
)
def test_failures_have_a_clear_status_and_one_row(client, fields, status, expected):
    response = client.chat(**fields)
    assert response.status_code == status
    assert expected in response.json()["error"]["message"]
    row = request_row(response)
    assert (row["http_status"], row["error"]) == (status, response.json()["error"]["code"])
    assert row["status"] == ("rejected" if status < 500 else "error")


def test_success_leaves_exactly_one_row(client):
    row = request_row(client.chat())
    assert row["status"] == "ok" and row["model_used"] == "mock-small"
    assert (row["tokens_in"], row["tokens_out"]) == (2, 5)
    assert 0 < row["upstream_ms"] <= row["latency_ms"]
    assert len(sql("SELECT 1 FROM requests WHERE tenant_id = $1", client.key["tenant_id"])) == 1


def test_provider_error_text_is_not_leaked(client, mock):
    mock.put("/control/mock-small", json={"error_rate": 1})
    response = client.chat("my secret prompt")
    assert response.status_code == 502
    assert "secret" not in response.text and "secret" not in str(request_row(response))


def test_failure_mid_stream_is_reported_without_done(client, mock):
    mock.put("/control/mock-small", json={"reply": "one two three", "fail_after_chunks": 2})
    response = client.chat(stream=True)
    assert "upstream_error" in response.text and "[DONE]" not in response.text
    assert request_row(response)["status"] == "error"


def test_disconnect_stops_the_provider_and_is_logged(client, mock):
    mock.put("/control/mock-small", json={"reply": "word " * 200, "chunk_ms": 20})
    payload = {"model": "fast", "messages": HELLO, "stream": True}
    with client.stream("POST", "/v1/chat/completions", json=payload) as response:
        next(response.iter_lines())
    eventually(lambda: mock.get("/control").json()["streams"]["aborted"])
    assert request_row(response)["status"] == "cancelled"


def test_shutdown_loses_no_rows(make_client, mock, mock_url):
    config = GatewayConfig.model_validate(base_config(mock_url))
    settings = Settings(
        admin_token=ADMIN_TOKEN, database_url=DATABASE_URL, redis_url=REDIS_URL, _env_file=None
    )
    with LiveServer(create_app(settings, config)) as url:
        app = make_client(url)
        for _ in range(20):
            app.chat()
    assert len(sql("SELECT 1 FROM requests WHERE tenant_id = $1", app.key["tenant_id"])) == 20
