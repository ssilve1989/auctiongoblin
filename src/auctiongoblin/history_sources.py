"""Price history from community sites that read the same Blizzard data we do.

Umbral Market: one request per house returns ~35 days of daily history for every item.
Free, on condition that a visible "Data by Umbral Market" link appears wherever the
prices are shown, and that the data is not resold or re-published as a price feed.
https://umbralmarket.com/forever/developers

auctionhouse.tk.gg: per-item hourly history (30 days) including inferred sales. It asks
for item histories to be fetched one at a time, not in loops over thousands of items,
so it is only used for single items a person is looking at and a short candidate list.
https://auctionhouse.tk.gg/data/

Both cover the US and EU regions only.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import httpx

from .analytics import DAY
from .store import DailyRow

UMBRAL_HISTORY_URL = "https://umbralmarket.com/api/forever/v1/history"
UMBRAL_HOME = "https://umbralmarket.com/forever"
TK_ITEM_URL = "https://auctionhouse.tk.gg/api/m/{region}-{ruleset}-{house}/item/{item}"
USER_AGENT = "forever-ah-desktop-collector/1.0"
SUPPORTED_REGIONS = frozenset({"us", "eu"})
TK_HOURS = 720  # 30 days of hourly history


class HistoryError(Exception):
    pass


def make_http(timeout: httpx.Timeout | None = None) -> httpx.Client:
    return httpx.Client(
        timeout=timeout or httpx.Timeout(60.0, connect=15.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    )


def _get_json(http: httpx.Client, url: str, params: dict[str, object]) -> dict[str, object] | None:
    """None for 404 (nothing there)."""
    try:
        resp = http.get(url, params=params)
    except httpx.HTTPError as exc:
        raise HistoryError(f"GET {url} failed: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise HistoryError(f"GET {url}: HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise HistoryError(f"GET {url}: not JSON") from exc
    if not isinstance(data, dict):
        raise HistoryError(f"GET {url}: expected a JSON object")
    return data


def parse_umbral_house(data: dict[str, object]) -> list[DailyRow]:
    """Rows from Umbral's whole-house daily history. A day is complete once it has ended
    by the time of the response's latest scan (`ts`); today's row is a running average."""
    days = data.get("days")
    items = data.get("items")
    fields = data.get("fields")
    scanned = data.get("ts")
    if not isinstance(days, list) or not isinstance(items, dict) or not isinstance(scanned, int):
        raise HistoryError("Umbral history response is missing days, items or ts")
    if not isinstance(fields, list):
        raise HistoryError("Umbral history response is missing fields")
    try:
        at = {name: fields.index(name) for name in ("minp", "mkt", "med", "qty")}
    except ValueError as exc:
        raise HistoryError(f"Umbral history fields changed: {fields}") from exc

    rows: list[DailyRow] = []
    for key, entries in items.items():
        try:
            item_id = int(key)
        except ValueError:
            continue
        if not isinstance(entries, list):
            continue
        for day, entry in zip(days, entries, strict=False):
            if not isinstance(entry, list) or not isinstance(day, int):
                continue
            try:
                min_price = int(entry[at["minp"]])
                market = int(round(entry[at["mkt"]]))
                median = int(round(entry[at["med"]]))
                quantity = float(entry[at["qty"]])
            except (TypeError, ValueError, IndexError):
                continue
            if min_price <= 0 or market <= 0:
                continue
            rows.append(DailyRow(item_id, day, min_price, market, median, quantity, day + DAY <= scanned))
    return rows


def fetch_umbral_house(http: httpx.Client, region: str, house_id: int) -> list[DailyRow]:
    if region not in SUPPORTED_REGIONS:
        raise HistoryError(f"history backfill covers US and EU only, not {region}")
    data = _get_json(http, UMBRAL_HISTORY_URL, {"region": region, "house": house_id})
    return parse_umbral_house(data) if data is not None else []  # 404: an empty house


@dataclass(frozen=True)
class ItemFlow:
    """One item's recent hourly sales from tk.gg."""

    hours: list[int]  # epoch seconds
    sold: list[int | None]  # units bought since the previous snapshot (None: no comparison)

    @property
    def sold_per_day(self) -> float | None:
        """Over the last 7 days of hours that had a comparison."""
        if not self.hours:
            return None
        cutoff = self.hours[-1] - 7 * DAY
        known = [s for t, s in zip(self.hours, self.sold, strict=True) if t >= cutoff and s is not None]
        if len(known) < 24:
            return None
        return round(sum(known) / (len(known) / 24), 2)


def parse_tk_item(data: dict[str, object]) -> ItemFlow:
    series = data.get("series")
    if not isinstance(series, dict):
        raise HistoryError("tk.gg item response has no series")
    times, sold = series.get("t"), series.get("sold")
    if not isinstance(times, list) or not isinstance(sold, list) or len(sold) != len(times):
        raise HistoryError("tk.gg item response changed: sold doesn't line up with t")
    return ItemFlow(
        hours=[int(t) // 1000 for t in times],
        sold=[int(v) if isinstance(v, int | float) else None for v in sold],
    )


def fetch_tk_item(
    http: httpx.Client, region: str, ruleset_id: int, house_id: int, item_id: int
) -> ItemFlow | None:
    """None when tk.gg has no data for the item (404) or doesn't cover the region."""
    if region not in SUPPORTED_REGIONS:
        return None
    url = TK_ITEM_URL.format(region=region, ruleset=ruleset_id, house=house_id, item=item_id)
    data = _get_json(http, url, {"hours": TK_HOURS})
    return parse_tk_item(data) if data is not None else None


class FlowCache:
    """tk.gg item histories, kept for an hour (the data changes hourly). Failures are
    cached too, briefly, so a down site isn't hammered. One long-lived client serves
    every region and ruleset, so a settings change never closes it under a request."""

    TTL_S = 3600
    FAILURE_TTL_S = 600
    TIMEOUT = httpx.Timeout(10.0, connect=5.0)  # a person is waiting on these

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or make_http(self.TIMEOUT)
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, int, int, int], tuple[float, ItemFlow | None]] = {}

    def cached(self, key: tuple[str, int, int, int]) -> tuple[bool, ItemFlow | None]:
        """key: (region, ruleset, house, item)."""
        with self._lock:
            hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return True, hit[1]
        return False, None

    def get(self, key: tuple[str, int, int, int]) -> ItemFlow | None:
        found, flow = self.cached(key)
        if found:
            return flow
        try:
            flow = fetch_tk_item(self._http, *key)
            ttl = self.TTL_S
        except HistoryError:
            flow, ttl = None, self.FAILURE_TTL_S
        with self._lock:
            self._cache[key] = (time.monotonic() + ttl, flow)
        return flow

    def close(self) -> None:
        self._http.close()
