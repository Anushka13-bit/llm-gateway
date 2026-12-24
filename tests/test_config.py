import pytest
from pydantic import ValidationError

from gateway.config import GatewayConfig, Settings, load_config
from tests.conftest import backend


@pytest.mark.parametrize("token", ["", "change-me", "change-me-change-me", "short"])
def test_weak_admin_token_stops_startup(token):
    with pytest.raises(ValidationError, match="ADMIN_TOKEN"):
        Settings(admin_token=token, _env_file=None)


def test_unknown_provider_is_rejected():
    with pytest.raises(ValidationError, match="unknown provider 'nope'"):
        GatewayConfig.model_validate(
            {"providers": {}, "models": {"fast": {"backends": [backend("m", "nope")]}}}
        )


def test_shipped_config_is_valid_and_has_no_mock():
    config = load_config("configs/gateway.yaml")
    assert "mock" not in str(config).lower()
