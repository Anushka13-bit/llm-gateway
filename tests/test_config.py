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


def test_demo_config_is_valid_and_all_mock():
    config = load_config("configs/demo.yaml")
    assert set(config.providers) == {"mock"}
    assert all(b.model.startswith("demo-mock") for t in config.models.values() for b in t.backends)


def test_admin_token_can_come_from_a_secrets_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    (tmp_path / "admin_token").write_text("a-token-from-a-file")
    assert Settings(_env_file=None, _secrets_dir=tmp_path).admin_token == "a-token-from-a-file"
