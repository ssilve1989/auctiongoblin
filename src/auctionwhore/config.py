"""User configuration: Battle.net credentials, which houses to track, where the addon lives."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from platformdirs import user_config_dir, user_data_dir

APP_NAME = "auctionwhore"

# Community-reported house IDs (identical in every region). Blackwater is the neutral
# auction house and reportedly takes a 15% cut instead of 5%.
BLACKWATER_HOUSE_IDS = frozenset({116, 117, 118, 121, 125})
FACTION_CUT = 0.05
BLACKWATER_CUT = 0.15

REGIONS = ("us", "eu", "kr", "tw")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    region: str = "us"
    ruleset_id: int = 2
    house_ids: tuple[int, ...] = ()
    poll_minutes: int = 20
    addon_dir: Path | None = None
    data_dir: Path = field(default_factory=lambda: Path(user_data_dir(APP_NAME, appauthor=False)))
    cut_overrides: dict[int, float] = field(default_factory=dict)
    addon_house_ids: tuple[int, ...] = ()  # houses written to Data.lua (default: all tracked)
    dashboard_port: int = 8765
    min_confidence: float = 0.4
    min_profit_copper: int = 10000  # 1 gold per purchase

    @property
    def export_house_ids(self) -> tuple[int, ...]:
        return self.addon_house_ids or self.house_ids

    @property
    def db_path(self) -> Path:
        return self.data_dir / "auctions.db"

    def ah_cut(self, house_id: int) -> float:
        if house_id in self.cut_overrides:
            return self.cut_overrides[house_id]
        return BLACKWATER_CUT if house_id in BLACKWATER_HOUSE_IDS else FACTION_CUT


def default_config_path() -> Path:
    override = os.environ.get("AUCTIONWHORE_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path(user_config_dir(APP_NAME, appauthor=False)) / "config.toml"


CONFIG_TEMPLATE = """\
# auctionwhore collector configuration.
#
# 1. Create an API client at https://develop.battle.net/access/clients
#    (any name; redirect URL can be http://localhost). Paste its ID and secret below.
#    You can also leave these empty and set BNET_CLIENT_ID / BNET_CLIENT_SECRET instead.
client_id = ""
client_secret = ""

# us, eu, kr or tw
region = "us"

# Forever has rulesets instead of realms: 1 PvP, 2 Normal, 3 RP, 15 RP-PvP.
# All rulesets currently report the same auction houses.
ruleset_id = 2

# Auction house IDs to track. Run `auctionwhore houses` to list them.
# Reported layout: Alliance 110 111 112 119 123, Horde 113 114 115 120 124,
# Blackwater (neutral) 116 117 118 121 125.
house_ids = []

# Houses written into the addon's Data.lua. Defaults to all of house_ids; list just the
# one you trade on to keep the file small and login fast.
# addon_house_ids = [111]

# Local dashboard with charts and signals: http://127.0.0.1:8765 while `run` is going.
dashboard_port = 8765

# Minutes between checks. Blizzard refreshes the data about once an hour;
# unchanged data is skipped, so checking more often only costs a tiny request.
poll_minutes = 20

# The AuctionWhore addon folder. The collector writes Data.lua here.
# Windows example: 'C:\\Program Files (x86)\\World of Warcraft\\_forever_\\Interface\\AddOns\\AuctionWhore'
# macOS example:   '/Applications/World of Warcraft/_forever_/Interface/AddOns/AuctionWhore'
addon_dir = "{addon_dir}"

# Deals must have at least this confidence (0-1) and total profit per purchase
# (copper; 10000 = 1g) to be listed. The addon has its own setting for the sniper.
min_confidence = 0.4
min_profit_copper = 10000

# Override the auction house cut for a house, e.g. {{ "111" = 0.05 }}
[cuts]
"""


def guess_addon_dir() -> str:
    candidates = [
        Path("/Applications/World of Warcraft/_forever_/Interface/AddOns/AuctionWhore"),
        Path("C:/Program Files (x86)/World of Warcraft/_forever_/Interface/AddOns/AuctionWhore"),
        Path("C:/Program Files/World of Warcraft/_forever_/Interface/AddOns/AuctionWhore"),
    ]
    for candidate in candidates:
        if candidate.parent.is_dir():
            return candidate.as_posix()
    return ""


def write_template(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CONFIG_TEMPLATE.format(addon_dir=guess_addon_dir()), encoding="utf-8")


def load_config(path: Path | None = None) -> Config:
    path = path or default_config_path()
    if not path.exists():
        raise ConfigError(f"No config file at {path}. Run `auctionwhore init` first.")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc
    return parse_config(raw)


def parse_config(raw: dict[str, object]) -> Config:
    client_id = os.environ.get("BNET_CLIENT_ID") or _str(raw, "client_id")
    client_secret = os.environ.get("BNET_CLIENT_SECRET") or _str(raw, "client_secret")
    if not client_id or not client_secret:
        raise ConfigError(
            "Battle.net client_id and client_secret are required "
            "(config file or BNET_CLIENT_ID / BNET_CLIENT_SECRET)."
        )

    region = _str(raw, "region") or "us"
    if region not in REGIONS:
        raise ConfigError(f"region must be one of {', '.join(REGIONS)}, got {region!r}")

    house_ids_raw = raw.get("house_ids", [])
    if not isinstance(house_ids_raw, list) or not all(isinstance(h, int) for h in house_ids_raw):
        raise ConfigError("house_ids must be a list of integers")

    addon_house_ids_raw = raw.get("addon_house_ids", [])
    if not isinstance(addon_house_ids_raw, list) or not all(isinstance(h, int) for h in addon_house_ids_raw):
        raise ConfigError("addon_house_ids must be a list of integers")

    addon_dir_raw = _str(raw, "addon_dir")
    data_dir_raw = _str(raw, "data_dir")

    cuts_raw = raw.get("cuts", {})
    if not isinstance(cuts_raw, dict):
        raise ConfigError("[cuts] must be a table of house id -> cut")
    cut_overrides: dict[int, float] = {}
    for key, value in cuts_raw.items():
        if not isinstance(value, int | float) or not 0 <= value < 1:
            raise ConfigError(f"cut for house {key} must be a number between 0 and 1")
        cut_overrides[int(key)] = float(value)

    defaults = Config(client_id=client_id, client_secret=client_secret)
    return Config(
        client_id=client_id,
        client_secret=client_secret,
        region=region,
        ruleset_id=_int(raw, "ruleset_id", defaults.ruleset_id),
        house_ids=tuple(house_ids_raw),
        addon_house_ids=tuple(addon_house_ids_raw),
        dashboard_port=_port(raw, "dashboard_port", defaults.dashboard_port),
        poll_minutes=max(5, _int(raw, "poll_minutes", defaults.poll_minutes)),
        addon_dir=Path(addon_dir_raw).expanduser() if addon_dir_raw else None,
        data_dir=Path(data_dir_raw).expanduser() if data_dir_raw else defaults.data_dir,
        cut_overrides=cut_overrides,
        min_confidence=_float(raw, "min_confidence", defaults.min_confidence),
        min_profit_copper=_int(raw, "min_profit_copper", defaults.min_profit_copper),
    )


def _str(raw: dict[str, object], key: str) -> str:
    value = raw.get(key, "")
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    return value.strip()


def _int(raw: dict[str, object], key: str, default: int) -> int:
    value = raw.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{key} must be an integer")
    return value


def _port(raw: dict[str, object], key: str, default: int) -> int:
    value = _int(raw, key, default)
    if not 1 <= value <= 65535:
        raise ConfigError(f"{key} must be between 1 and 65535")
    return value


def _float(raw: dict[str, object], key: str, default: float) -> float:
    value = raw.get(key, default)
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ConfigError(f"{key} must be a number")
    return float(value)
