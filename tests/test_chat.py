import time

import httpx
import openai
import pytest

HELLO = [{"role": "user", "content": "hello there"}]


@pytest.fixture
def sdk(gateway):
    return openai.OpenAI(base_url=f"{gateway}/v1", api_key="unused", max_retries=0)


def test_normal_response(sdk, mock):
    response = sdk.chat.completions.create(model="fast", messages=HELLO)
    assert response.choices[0].message.content == "Mock answer to: hello there"
    assert response.choices[0].finish_reason == "stop"
    assert response.usage.prompt_tokens == 2


def test_streaming_response(sdk, mock):
    options = {"include_usage": True}
    chunks = list(
        sdk.chat.completions.create(model="fast", messages=HELLO, stream=True, stream_options=options)
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == "Mock answer to: hello there"
    assert chunks[-1].usage.completion_tokens == 5


def test_text_parts_are_joined(sdk, mock):
    parts = [{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}]
    sdk.chat.completions.create(model="fast", messages=[{"role": "user", "content": parts}])
    assert mock.get("/control").json()["requests"][-1]["messages"] == [{"role": "user", "content": "hello"}]


@pytest.mark.parametrize("stream", [False, True])
def test_dead_upstream_is_an_error_status(gateway, stream):
    response = httpx.post(
        f"{gateway}/v1/chat/completions", json={"model": "dead", "messages": HELLO, "stream": stream}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


def test_failure_mid_stream_is_reported_without_done(gateway, mock):
    mock.put("/control/mock-small", json={"reply": "one two three", "fail_after_chunks": 2})
    body = httpx.post(
        f"{gateway}/v1/chat/completions", json={"model": "fast", "messages": HELLO, "stream": True}
    ).text
    assert "upstream_error" in body and "[DONE]" not in body


def test_disconnect_stops_the_provider(gateway, mock):
    mock.put("/control/mock-small", json={"reply": "word " * 200, "chunk_ms": 20})
    payload = {"model": "fast", "messages": HELLO, "stream": True}
    with httpx.stream("POST", f"{gateway}/v1/chat/completions", json=payload) as response:
        next(response.iter_lines())
    deadline = time.monotonic() + 3
    while not (streams := mock.get("/control").json()["streams"])["aborted"]:
        assert time.monotonic() < deadline, "provider kept generating after the client left"
        time.sleep(0.05)
    assert streams["finished"] == 0


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"tools": []}, "tools"),
        ({"messages": []}, "messages"),
        ({"messages": [{"role": "user", "content": [{"type": "image_url"}]}]}, "only text"),
        ({"model": "nope"}, "Unknown model"),
    ],
)
def test_bad_requests_name_the_problem(gateway, extra, expected):
    response = httpx.post(f"{gateway}/v1/chat/completions", json={"model": "fast", "messages": HELLO} | extra)
    assert response.status_code == 400
    assert expected in response.json()["error"]["message"]
