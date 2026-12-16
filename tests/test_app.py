import time
import tomllib
from pathlib import Path

import httpx

from auctiongoblin.app import AppController
from auctiongoblin.bnet import BnetClient
from auctiongoblin.config import Config, parse_config, render_config
from auctiongoblin.market import AnalysisCache
from auctiongoblin.service import CollectorService, LogBuffer


def test_rendered_config_round_trips_every_setting():
    config = Config(
        client_id='a"b',
        client_secret="s\\x",
        region="eu",
        ruleset_id=3,
        house_ids=(111, 116),
        addon_house_ids=(111,),
        addon_dir=Path("C:/Program Files (x86)/World of Warcraft/_forever_/Interface/AddOns/AuctionGoblin"),
        data_dir=Path("/data/aw"),
        cut_overrides={111: 0.1},
        poll_minutes=30,
        dashboard_port=9000,
        min_confidence=0.55,
        min_profit_copper=25000,
        auto_update=False,
        github_token="github_pat_x",
    )
    assert parse_config(tomllib.loads(render_config(config))) == config


def test_first_run_creates_a_config_and_waits_for_setup(tmp_path: Path):
    path = tmp_path / "config.toml"
    app = AppController(path, LogBuffer(), [])
    assert path.exists()
    assert app.settings()["problem"] == "Add your Battle.net client ID and secret."
    assert app.start_collector() is not None
    assert not app.service.running


def test_saving_settings_validates_and_keeps_hidden_fields(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(
        f'client_id = ""\nclient_secret = ""\ndata_dir = "{tmp_path.as_posix()}"\n[cuts]\n"111" = 0.07\n'
    )
    app = AppController(path, LogBuffer(), [])

    bad = app.save_settings({**app.settings(), "poll_minutes": "often"})
    assert bad["ok"] is False

    good = app.save_settings({**app.settings(), "house_ids": [111], "region": "eu"})
    app.close()

    assert good["ok"] is True
    saved = parse_config(tomllib.loads(path.read_text()), require_credentials=False)
    assert saved.house_ids == (111,)
    assert saved.region == "eu"
    assert saved.cut_overrides == {111: 0.07}
    assert saved.data_dir == tmp_path


def test_service_collects_then_stops_between_cycles(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.battle.net":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 86400})
        if request.url.path == "/data/wow/ruleset/2/auctions/":
            return httpx.Response(200, json={"auctions": [{"id": 111, "name": "Alliance"}]})
        return httpx.Response(200, json={"auctions": []}, headers={"Last-Modified": "v1"})

    def make_client(config: Config) -> BnetClient:
        return BnetClient("a", "b", "us", http=httpx.Client(transport=httpx.MockTransport(handler)))

    config = Config(
        client_id="a",
        client_secret="b",
        house_ids=(111,),
        data_dir=tmp_path,
        poll_minutes=60,
        history_backfill=False,
    )
    log = LogBuffer()
    service = CollectorService(log, lambda cache, store: [], make_client)
    service.start(config, AnalysisCache(config))
    deadline = time.monotonic() + 5
    while service.status().last_run_at is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.status().state == "idle"
    assert service.stop(timeout=5)
    assert service.status().state == "stopped"
    lines = [line for _, line in log.since(0)]
    assert any("house 111 items: 0 listings" in line for line in lines)
    assert lines[-1].endswith("collector stopped")


def test_secrets_from_environment_are_not_written_to_the_config(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BNET_CLIENT_SECRET", "from-env")
    monkeypatch.setenv("AUCTIONGOBLIN_GITHUB_TOKEN", "env-token")
    path = tmp_path / "config.toml"
    path.write_text(f'client_id = "id"\nclient_secret = ""\ndata_dir = "{tmp_path.as_posix()}"\n')
    app = AppController(path, LogBuffer(), [])
    assert app.settings()["client_secret"] == "from-env"

    assert app.save_settings({**app.settings(), "poll_minutes": 30})["ok"] is True
    app.close()

    raw = tomllib.loads(path.read_text())
    assert raw["client_secret"] == ""
    assert raw["github_token"] == ""
    assert raw["poll_minutes"] == 30
    assert app.config.client_secret == "from-env"


def configured(tmp_path: Path, port: int = 0) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'client_id = "id"\nclient_secret = "secret"\nhouse_ids = [111]\n'
        f'data_dir = "{tmp_path.as_posix()}"\ndashboard_port = {port or free_port()}\n'
    )
    return path


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(condition, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)


class FakeService:
    """Stands in for the collector so settings tests make no network calls."""

    def __init__(self) -> None:
        self.running = False
        self.starts = 0

    def start(self, config, cache) -> None:
        self.running = True
        self.starts += 1

    def stop(self, timeout=None) -> bool:
        self.running = False
        return True


def test_saving_settings_leaves_a_stopped_collector_stopped(tmp_path: Path):
    app = AppController(configured(tmp_path), LogBuffer(), [])
    fake = FakeService()
    app.service = fake

    assert app.save_settings({**app.settings(), "min_confidence": 0.5})["ok"] is True
    time.sleep(0.1)

    assert fake.starts == 0


def test_the_save_that_completes_setup_starts_collecting(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(f'client_id = ""\nclient_secret = ""\ndata_dir = "{tmp_path.as_posix()}"\n')
    app = AppController(path, LogBuffer(), [])
    fake = FakeService()
    app.service = fake

    app.save_settings({**app.settings(), "client_id": "a", "client_secret": "b", "house_ids": [111]})
    wait_until(lambda: fake.starts == 1)

    assert fake.starts == 1


def test_a_busy_port_is_refused_before_anything_is_saved(tmp_path: Path):
    import socket

    path = configured(tmp_path)
    app = AppController(path, LogBuffer(), [])
    app.start_server()
    before = path.read_text()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        busy = taken.getsockname()[1]
        result = app.save_settings({**app.settings(), "dashboard_port": busy})
    app.close()

    assert result["ok"] is False
    assert "in use" in str(result["error"])
    assert path.read_text() == before


def test_an_unwritable_config_reports_an_error_instead_of_raising(tmp_path: Path, monkeypatch):
    app = AppController(configured(tmp_path), LogBuffer(), [])

    def refuse(path, config):
        raise PermissionError("locked")

    monkeypatch.setattr("auctiongoblin.app.save_config", refuse)
    result = app.save_settings(app.settings())

    assert result["ok"] is False
    assert "locked" in str(result["error"])


def test_service_that_cannot_open_its_database_shows_stopped_with_the_error(tmp_path: Path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    config = Config(client_id="a", client_secret="b", house_ids=(111,), data_dir=blocker / "data")
    log = LogBuffer()
    service = CollectorService(log, lambda cache, store: [])

    service.start(config, AnalysisCache(config))
    wait_until(lambda: service.status().state == "stopped")

    assert service.status().state == "stopped"
    assert service.status().last_error
    assert any("stopped unexpectedly" in line for _, line in log.since(0))


def test_update_that_cannot_relaunch_brings_the_app_back(tmp_path: Path, monkeypatch):
    from auctiongoblin.updater import parse_release

    exe = tmp_path / "auctiongoblin"
    exe.write_bytes(b"x")
    release = parse_release({"tag_name": "v99.0.0", "assets": []})
    monkeypatch.setattr("auctiongoblin.app.running_executable", lambda: exe)
    monkeypatch.setattr("auctiongoblin.app.fetch_latest", lambda repo, token: release)
    monkeypatch.setattr("auctiongoblin.app.apply_update", lambda *args: None)

    def broken(*args, **kwargs):
        raise OSError("blocked by antivirus")

    monkeypatch.setattr("auctiongoblin.app.relaunch", broken)
    app = AppController(configured(tmp_path), LogBuffer(), [])
    app.start_server()
    fake = FakeService()
    fake.running = True
    app.service = fake
    exited: list[bool] = []
    app.on_exit = lambda: exited.append(True)

    result = app.install_update()

    assert result["ok"] is False
    assert "could not start" in str(result["error"])
    assert app.server is not None
    assert fake.running
    assert not app.update.applying
    assert not exited
    app.close()
