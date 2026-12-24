import httpx
import pytest

from gateway.auth import hash_key
from tests.conftest import request_row, sql


@pytest.mark.parametrize("header", [None, "Bearer", "Basic abc", "Bearer gw-wrong"])
def test_bad_keys_get_401(gateway, header):
    headers = {"Authorization": header} if header else {}
    response = httpx.post(f"{gateway}/v1/chat/completions", json={}, headers=headers)
    assert response.status_code == 401
    assert "error" in response.json()


def test_revoked_key_gets_401(client):
    assert client.chat().status_code == 200
    sql("UPDATE api_keys SET revoked_at = now() WHERE id = $1", client.key["key_id"])
    assert client.chat().status_code == 401


def test_only_the_hash_is_stored(make_key):
    key = make_key()
    row = sql("SELECT * FROM api_keys WHERE id = $1", key["key_id"])[0]
    assert row["key_hash"] == hash_key(key["api_key"])
    assert key["api_key"] not in str(row)


def test_model_permissions(gateway, make_client, mock):
    limited = make_client(gateway, allowed_models=["fast"])
    assert limited.chat(model="fast").status_code == 200
    denied = limited.chat(model="best")
    assert denied.status_code == 403 and request_row(denied)["error"] == "model_not_allowed"
    assert [m["id"] for m in limited.get("/v1/models").json()["data"]] == ["fast"]


def test_models_hides_aliases_without_a_provider(client):
    ids = [m["id"] for m in client.get("/v1/models").json()["data"]]
    assert "fast" in ids and "off" not in ids
