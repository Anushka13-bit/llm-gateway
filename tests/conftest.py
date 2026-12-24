import asyncio
import os
import time

import asyncpg
import httpx
import pytest
import redis

from gateway.auth import create_key
from gateway.config import GatewayConfig, Settings
from gateway.main import create_app
from gateway.migrate import migrate
from mock_provider.main import create_app as create_mock
from scripts.live import LiveServer

# Each parallel test worker gets its own database, so tests never see each other's rows.
WORKER = os.getenv("PYTEST_XDIST_WORKER", "gw0")
SERVER_URL = os.getenv("TEST_DATABASE_SERVER", "postgresql://gateway:gateway@localhost:5544")
DATABASE_URL = f"{SERVER_URL}/test_{WORKER}"
REDIS_URL = f"{os.getenv('TEST_REDIS_SERVER', 'redis://localhost:6380')}/{int(WORKER[2:]) + 1}"
ADMIN_TOKEN = "test-admin-token-123"
PRICE = {"input": 1, "output": 2}


def backend(model: str, provider: str = "mock", price: dict = PRICE) -> dict:
    return {"provider": provider, "model": model, "price": price}


def sql(query: str, *args) -> list[dict]:
    async def run():
        conn = await asyncpg.connect(DATABASE_URL)
        try:
            return [dict(r) for r in await conn.fetch(query, *args)]
        finally:
            await conn.close()

    return asyncio.run(run())


def eventually(check, timeout: float = 3):
    """Poll until check() returns something truthy. For work the gateway does after replying."""
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, "condition was not met in time"
        time.sleep(0.03)
    return value


def request_row(response) -> dict:
    trace_id = response.headers["x-trace-id"]
    return eventually(lambda: sql("SELECT * FROM requests WHERE trace_id = $1::text::uuid", trace_id))[0]


@pytest.fixture(scope="session", autouse=True)
def database():
    async def prepare():
        conn = await asyncpg.connect(f"{SERVER_URL}/gateway")
        await conn.execute(f"DROP DATABASE IF EXISTS test_{WORKER} WITH (FORCE)")
        await conn.execute(f"CREATE DATABASE test_{WORKER}")
        await conn.close()
        await migrate(DATABASE_URL)
        await migrate(DATABASE_URL)  # migrations must be safe to repeat

    asyncio.run(prepare())
    redis.Redis.from_url(REDIS_URL).flushdb()


@pytest.fixture
def make_key():
    """Create a key for a new tenant (or the named one). Returns dict with api_key, key_id, tenant_id."""

    def make(tenant: str | None = None, **limits) -> dict:
        async def run():
            conn = await asyncpg.connect(DATABASE_URL)
            try:
                return await create_key(conn, tenant or f"tenant-{time.time_ns()}", **limits)
            finally:
                await conn.close()

        return asyncio.run(run())

    return make


@pytest.fixture(scope="session")
def mock_url():
    with LiveServer(create_mock()) as url:
        yield url


@pytest.fixture
def mock(mock_url):
    """Control client for the mock provider, reset for each test."""
    with httpx.Client(base_url=mock_url) as client:
        client.delete("/control")
        yield client


def seen(mock) -> list[dict]:
    return mock.get("/control").json()["requests"]


def base_config(mock_url: str) -> dict:
    return {
        "providers": {
            "mock": {"type": "openai_compat", "base_url": f"{mock_url}/v1", "timeout_s": 2},
            "dead": {"type": "openai_compat", "base_url": "http://127.0.0.1:1/v1"},
            "no_key": {
                "type": "anthropic",
                "base_url": "http://127.0.0.1:1",
                "api_key_env": "UNSET_TEST_KEY",
            },
        },
        "resilience": {"backoff_s": 0.01},
        "models": {
            "fast": {"backends": [backend("mock-small")]},
            "best": {"backends": [backend("mock-large", price={"input": 10, "output": 20})]},
            "dead": {"backends": [backend("mock-small", "dead")]},
            "off": {"backends": [backend("claude", "no_key")]},
        },
    }


@pytest.fixture
def make_gateway(mock_url):
    """Start a gateway, optionally with other Redis or config sections. Returns its base URL."""
    servers = []

    def start(redis_url: str = REDIS_URL, **overrides) -> str:
        config = GatewayConfig.model_validate(base_config(mock_url) | overrides)
        settings = Settings(
            admin_token=ADMIN_TOKEN, database_url=DATABASE_URL, redis_url=redis_url, _env_file=None
        )
        server = LiveServer(create_app(settings, config))
        url = server.__enter__()
        servers.append(server)
        return url

    yield start
    for server in servers:
        server.__exit__()


class Client(httpx.Client):
    """An app using the gateway with one API key.

    Every connection is kept. Otherwise httpx, when shared by threads, can close a "spare" connection
    that another thread has just picked up, and that request then hangs until it times out.
    """

    def __init__(self, **kwargs):
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
        super().__init__(limits=limits, **kwargs)

    def chat(self, content="hello there", model="fast", headers=None, **fields) -> httpx.Response:
        messages = fields.pop("messages", [{"role": "user", "content": content}])
        body = {"model": model, "messages": messages} | fields
        return self.post("/v1/chat/completions", json=body, headers=headers)


@pytest.fixture
def make_client(make_key):
    clients = []

    def make(url: str, **key_options) -> Client:
        key = make_key(**key_options)
        client = Client(base_url=url, headers={"Authorization": f"Bearer {key['api_key']}"}, timeout=30)
        client.key = key
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()


@pytest.fixture
def gateway(make_gateway):
    return make_gateway()


@pytest.fixture
def admin(gateway):
    with httpx.Client(base_url=gateway, headers={"X-Admin-Token": ADMIN_TOKEN}) as c:
        yield c


@pytest.fixture
def client(gateway, make_client, mock):
    return make_client(gateway)
