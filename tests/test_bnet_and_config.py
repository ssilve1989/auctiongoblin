import httpx
import pytest

from auctiongoblin.bnet import BnetClient
from auctiongoblin.config import ConfigError, parse_config


def make_client(handler) -> BnetClient:
    return BnetClient("id", "secret", "us", http=httpx.Client(transport=httpx.MockTransport(handler)))


def token_response():
    return httpx.Response(200, json={"access_token": "tok", "expires_in": 86400})


def test_house_index_uses_trailing_slash_and_forever_namespace():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.battle.net":
            return token_response()
        seen.append(request)
        return httpx.Response(200, json={"auctions": [{"id": 111, "name": "Alliance"}]})

    make_client(handler).auction_house_index(2)

    [request] = seen
    assert request.url.path == "/data/wow/ruleset/2/auctions/"
    assert request.url.params["namespace"] == "dynamic-forever-us"
    assert request.headers["Authorization"] == "Bearer tok"


def test_if_modified_since_304_is_reported_as_not_modified():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.battle.net":
            return token_response()
        assert request.headers["If-Modified-Since"] == "Sat, 12 Dec 2026 10:00:00 GMT"
        return httpx.Response(304)

    result = make_client(handler).house_auctions(2, 111, "Sat, 12 Dec 2026 10:00:00 GMT")

    assert result.not_modified


def test_expired_token_is_refreshed_once():
    tokens = iter(["old", "new"])
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.battle.net":
            return httpx.Response(200, json={"access_token": next(tokens), "expires_in": 86400})
        calls.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        return httpx.Response(200, json={"auctions": []}, headers={"Last-Modified": "x"})

    result = make_client(handler).house_auctions(2, 111)

    assert calls == ["Bearer old", "Bearer new"]
    assert result.last_modified == "x"


def test_item_name_falls_back_to_classic_namespace():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.battle.net":
            return token_response()
        if request.url.params["namespace"] == "static-forever-us":
            return httpx.Response(404)
        return httpx.Response(200, json={"name": "Linen Cloth"})

    assert make_client(handler).item_name(2589) == "Linen Cloth"


def test_config_requires_credentials(monkeypatch):
    monkeypatch.delenv("BNET_CLIENT_ID", raising=False)
    monkeypatch.delenv("BNET_CLIENT_SECRET", raising=False)

    with pytest.raises(ConfigError, match="client_id"):
        parse_config({"house_ids": [111]})


def test_config_blackwater_cut_and_overrides(monkeypatch):
    monkeypatch.delenv("BNET_CLIENT_ID", raising=False)
    config = parse_config(
        {"client_id": "a", "client_secret": "b", "house_ids": [111, 117], "cuts": {"111": 0.1}}
    )

    assert config.ah_cut(117) == 0.15
    assert config.ah_cut(111) == 0.1
    assert config.ah_cut(113) == 0.05


@pytest.mark.parametrize("port", [0, 87650])
def test_config_rejects_impossible_dashboard_port(monkeypatch, port):
    monkeypatch.delenv("BNET_CLIENT_ID", raising=False)

    with pytest.raises(ConfigError, match="dashboard_port"):
        parse_config({"client_id": "a", "client_secret": "b", "house_ids": [111], "dashboard_port": port})


def test_no_command_from_source_creates_the_config_first(tmp_path):
    from auctiongoblin.cli import main

    path = tmp_path / "config.toml"
    assert main(["--config", str(path)]) == 0
    assert path.exists()
