import httpx

from gateway.main import create_app


async def test_health():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
        response = await client.get("/health")
    assert response.status_code == 200
