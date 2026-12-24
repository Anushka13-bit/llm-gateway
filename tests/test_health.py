import httpx


def test_health(gateway):
    assert httpx.get(f"{gateway}/health").json() == {"status": "ok"}
