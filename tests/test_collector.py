import threading
from dataclasses import replace
from pathlib import Path

import httpx
from luaparser import ast

from auctiongoblin.bnet import BnetClient, BnetError
from auctiongoblin.collector import collect_once, export, fill_names
from auctiongoblin.config import Config
from auctiongoblin.store import Store


class FakeBattleNet:
    """Serves a house index and one house whose contents the test can swap."""

    def __init__(self) -> None:
        self.version = 1
        self.items: dict[str, object] = {"auctions": []}
        self.commodities: dict[str, object] = {"auctions": []}
        self.honour_ims = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.battle.net":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 86400})
        path = request.url.path
        last_modified = f"v{self.version}"
        if path == "/data/wow/ruleset/2/auctions/":
            return httpx.Response(200, json={"auctions": [{"id": 111, "name": "Alliance AH"}]})
        if self.honour_ims and request.headers.get("If-Modified-Since") == last_modified:
            return httpx.Response(304)
        headers = {"Last-Modified": last_modified}
        if path == "/data/wow/ruleset/2/auctions/111":
            return httpx.Response(200, json=self.items, headers=headers)
        if path == "/data/wow/ruleset/2/auctions/111/commodities":
            return httpx.Response(200, json=self.commodities, headers=headers)
        return httpx.Response(404)


def setup(tmp_path: Path) -> tuple[FakeBattleNet, Config, BnetClient, Store, list[str]]:
    fake = FakeBattleNet()
    addon = tmp_path / "AuctionGoblin"
    addon.mkdir()
    config = Config(
        client_id="a",
        client_secret="b",
        house_ids=(111,),
        addon_dir=addon,
        data_dir=tmp_path,
        min_profit_copper=1,
    )
    client = BnetClient("a", "b", "us", http=httpx.Client(transport=httpx.MockTransport(fake.handler)))
    logs: list[str] = []
    return fake, config, client, Store(config.db_path), logs


def test_collect_then_export_writes_loadable_data(tmp_path: Path):
    fake, config, client, store, logs = setup(tmp_path)
    fake.items = {
        "auctions": [
            {"id": 1, "item": {"id": 7}, "buyout": 1000, "quantity": 1, "time_left": "VERY_LONG"},
        ]
    }
    fake.commodities = {
        "auctions": [{"id": 2, "item": {"id": 2589}, "quantity": 20, "unit_price": 45}],
    }

    assert collect_once(config, client, store, logs.append)
    path = export(config, store, logs.append)

    assert path is not None
    content = path.read_text()
    ast.parse(content)
    assert "AuctionGoblinData.houses[111] = house" in content
    assert 'name = "Alliance AH"' in content
    assert "t[7]={1000,1000,1," in content
    assert "t[2589]={45,45,20," in content


def test_unchanged_data_is_not_stored_twice(tmp_path: Path):
    fake, config, client, store, logs = setup(tmp_path)

    assert collect_once(config, client, store, logs.append)
    assert not collect_once(config, client, store, logs.append)  # 304

    fake.honour_ims = False  # server ignores If-Modified-Since: Last-Modified still matches
    assert not collect_once(config, client, store, logs.append)

    fake.version = 2  # new header, identical body: digest still says unchanged
    assert not collect_once(config, client, store, logs.append)

    fake.version = 3
    fake.items = {"auctions": [{"id": 9, "item": {"id": 7}, "buyout": 5, "time_left": "LONG"}]}
    fake.commodities = {"auctions": [{"id": 8, "item": {"id": 3}, "quantity": 1, "unit_price": 5}]}
    assert collect_once(config, client, store, logs.append)
    assert [count for _, _, count, _, _ in store.stats()] == [2, 2]


def test_response_without_auctions_list_is_skipped_not_stored_empty(tmp_path: Path):
    fake, config, client, store, logs = setup(tmp_path)
    fake.items = {"auctions": [{"id": 1, "item": {"id": 7}, "buyout": 10, "time_left": "VERY_LONG"}]}
    collect_once(config, client, store, logs.append)

    fake.version = 2
    fake.items = {"id": 111, "name": "Alliance AH"}
    collect_once(config, client, store, logs.append)

    assert any("no auctions list" in line for line in logs)
    assert store.conn.execute("SELECT COUNT(*) FROM sales").fetchone() == (0,)
    assert store.conn.execute("SELECT COUNT(*) FROM live_listings WHERE kind='items'").fetchone() == (1,)


def test_export_without_addon_dir_is_skipped(tmp_path: Path):
    _, config, _, store, logs = setup(tmp_path)

    assert export(replace(config, addon_dir=None), store, logs.append) is None


class NameClient:
    """Stands in for BnetClient.item_name: names, unknown items, and items that error."""

    def __init__(self, names: dict[int, str | None], broken: frozenset[int] = frozenset()) -> None:
        self.names = names
        self.broken = broken
        self.asked: list[int] = []

    def item_name(self, item_id: int) -> str | None:
        self.asked.append(item_id)
        if item_id in self.broken:
            raise BnetError(f"GET /data/wow/item/{item_id}: HTTP 500")
        return self.names.get(item_id)


def test_one_failing_item_does_not_block_the_names_after_it(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    client = NameClient({2: "Dawn Armor", 3: "Linen Cloth"}, broken=frozenset({1}))

    fill_names(client, store, [1, 2, 3], lambda _msg: None)

    assert store.names([1, 2, 3]) == {2: "Dawn Armor", 3: "Linen Cloth"}
    assert store.missing_names([1, 2, 3]) == [1]


def test_repeated_errors_pause_lookups_until_the_next_cycle(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    client = NameClient({4: "Silk Cloth"}, broken=frozenset({1, 2, 3}))

    fill_names(client, store, [1, 2, 3, 4], lambda _msg: None, workers=1)

    assert client.asked == [1, 2, 3]
    assert store.missing_names([1, 2, 3, 4]) == [1, 2, 3, 4]


class SlowNameClient:
    """Each lookup waits until four are running at once, so it only finishes in parallel."""

    def __init__(self) -> None:
        self.barrier = threading.Barrier(4, timeout=5)

    def item_name(self, item_id: int) -> str | None:
        self.barrier.wait()
        return f"Item {item_id}"


def test_names_are_looked_up_in_parallel(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    ids = list(range(1, 9))

    looked_up = fill_names(SlowNameClient(), store, ids, lambda _msg: None, workers=4)

    assert looked_up == 8
    assert store.names(ids) == {i: f"Item {i}" for i in ids}


def test_items_blizzard_has_no_name_for_are_retried_after_a_week(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    store.cache_name(9, None, now=1_000_000)

    assert store.missing_names([9], now=1_000_000 + 6 * 86400) == []
    assert store.missing_names([9], now=1_000_000 + 8 * 86400) == [9]


def test_names_unknown_before_the_upgrade_are_retried(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    store.conn.execute("INSERT INTO item_names (item_id, name) VALUES (9, NULL), (10, 'Wool Cloth')")
    store.conn.commit()

    assert store.missing_names([9, 10]) == [9]
