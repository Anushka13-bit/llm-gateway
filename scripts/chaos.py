"""Success rate with one provider failing. Usage: python -m scripts.chaos [error_rate] [requests]

Starts its own mock providers and gateway. Needs the Compose databases.
"""

import asyncio
import collections
import sys

import asyncpg
import httpx

from gateway.auth import create_key
from gateway.config import GatewayConfig, Settings
from gateway.main import create_app
from mock_provider.main import create_app as create_mock
from scripts.live import LiveServer


async def main(error_rate: float, total: int) -> None:
    price = {"input": 1, "output": 2}
    with LiveServer(create_mock()) as flaky, LiveServer(create_mock()) as healthy:
        async with httpx.AsyncClient() as control:
            await control.put(f"{flaky}/control/m", json={"error_rate": error_rate, "latency_ms": 20})
        config = GatewayConfig.model_validate(
            {
                "providers": {
                    "flaky": {"type": "openai_compat", "base_url": f"{flaky}/v1"},
                    "healthy": {"type": "openai_compat", "base_url": f"{healthy}/v1"},
                },
                "models": {
                    "fast": {
                        "backends": [
                            {"provider": p, "model": "m", "price": price} for p in ("flaky", "healthy")
                        ]
                    }
                },
            }
        )
        settings = Settings(admin_token="chaos-script-token")
        db = await asyncpg.connect(settings.database_url)
        key = await create_key(db, "chaos", rpm_limit=10**6, tpm_limit=10**9)
        await db.close()
        with LiveServer(create_app(settings, config)) as gateway:
            headers = {"Authorization": f"Bearer {key['api_key']}"}
            async with httpx.AsyncClient(base_url=gateway, headers=headers, timeout=60) as client:
                gate = asyncio.Semaphore(20)

                async def one(n: int) -> int:
                    async with gate:
                        body = {
                            "model": "fast",
                            "stream": n % 2 == 0,
                            "messages": [{"role": "user", "content": "hi"}],
                        }
                        return (await client.post("/v1/chat/completions", json=body)).status_code

                codes = collections.Counter(await asyncio.gather(*(one(n) for n in range(total))))
        reached = {}
        async with httpx.AsyncClient() as control:
            for name, url in (("flaky", flaky), ("healthy", healthy)):
                reached[name] = len((await control.get(f"{url}/control")).json()["requests"])
    print(f"provider error rate {error_rate:.0%}, {total} requests, success {codes[200] / total:.2%}")
    print("status codes:", dict(codes), "| upstream calls:", reached)


if __name__ == "__main__":
    args = sys.argv[1:]
    asyncio.run(main(float(args[0]) if args else 0.3, int(args[1]) if len(args) > 1 else 500))
