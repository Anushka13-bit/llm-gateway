import httpx
import pytest

from gateway.config import GatewayConfig, Settings
from gateway.main import create_app
from mock_provider.main import create_app as create_mock
from tests.live import LiveServer

ADMIN_TOKEN = "test-admin-token-123"
PRICE = {"input": 1, "output": 2}


def backend(model: str, provider: str = "mock", price: dict = PRICE) -> dict:
    return {"provider": provider, "model": model, "price": price}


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


def base_config(mock_url: str) -> dict:
    return {
        "providers": {
            "mock": {"type": "openai_compat", "base_url": f"{mock_url}/v1", "timeout_s": 2},
            "dead": {"type": "openai_compat", "base_url": "http://127.0.0.1:1/v1"},
        },
        "models": {
            "fast": {"backends": [backend("mock-small")]},
            "best": {"backends": [backend("mock-large", price={"input": 10, "output": 20})]},
            "dead": {"backends": [backend("mock-small", "dead")]},
        },
    }


@pytest.fixture
def make_gateway(mock_url):
    """Start a gateway, optionally with config sections replaced. Returns its base URL."""
    servers = []

    def start(**overrides) -> str:
        config = GatewayConfig.model_validate(base_config(mock_url) | overrides)
        server = LiveServer(create_app(Settings(admin_token=ADMIN_TOKEN, _env_file=None), config))
        url = server.__enter__()
        servers.append(server)
        return url

    yield start
    for server in servers:
        server.__exit__()


@pytest.fixture
def gateway(make_gateway):
    return make_gateway()
