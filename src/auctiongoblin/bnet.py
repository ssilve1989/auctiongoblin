"""Battle.net Game Data API client for WoW: Forever.

Forever has no realms: auction data hangs off *rulesets* in the `dynamic-forever-{region}`
namespace. These routes are community-documented, not officially, so the client is
deliberately tolerant and `auctiongoblin probe` exists to check them against the live API.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Literal

import httpx

TOKEN_URL = "https://oauth.battle.net/token"
NamespaceKind = Literal["dynamic", "static"]

# Item metadata is patchy in static-forever (~40% of AH items 404), so fall back to
# Classic Era and then retail when looking up names.
STATIC_FALLBACKS = ("static-forever-{region}", "static-classic1x-{region}", "static-{region}")


class BnetError(Exception):
    pass


@dataclass(frozen=True)
class FetchResult:
    status: int
    data: dict[str, object] | None
    last_modified: str | None
    elapsed_s: float
    size_bytes: int
    digest: str | None = None  # sha256 of the body, to spot re-served identical data

    @property
    def not_modified(self) -> bool:
        return self.status == 304


class BnetClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        region: str,
        http: httpx.Client | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self.region = region
        self._http = http or httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))
        self._token: str | None = None
        self._token_expires_at = 0.0

    @property
    def base_url(self) -> str:
        return f"https://{self.region}.api.blizzard.com"

    def close(self) -> None:
        self._http.close()

    def _access_token(self, force: bool = False) -> str:
        if self._token and not force and time.time() < self._token_expires_at - 60:
            return self._token
        resp = self._http.post(
            TOKEN_URL,
            data={"grant_type": "client_credentials"},
            auth=(self._client_id, self._client_secret),
        )
        if resp.status_code != 200:
            raise BnetError(f"OAuth token request failed: HTTP {resp.status_code} {resp.text[:200]}")
        body = resp.json()
        token = body.get("access_token")
        if not isinstance(token, str):
            raise BnetError("OAuth response did not include an access_token")
        self._token = token
        self._token_expires_at = time.time() + float(body.get("expires_in", 3600))
        return token

    def get(
        self,
        path: str,
        namespace: str,
        if_modified_since: str | None = None,
        allow_404: bool = False,
    ) -> FetchResult:
        """GET a Game Data route. Retries rate limits and server errors with backoff."""
        url = f"{self.base_url}{path}"
        params = {"namespace": namespace, "locale": "en_US"}
        refreshed = False
        for attempt in range(4):
            headers = {"Authorization": f"Bearer {self._access_token()}"}
            if if_modified_since:
                headers["If-Modified-Since"] = if_modified_since
            started = time.monotonic()
            try:
                resp = self._http.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt == 3:
                    raise BnetError(f"GET {path} failed: {exc}") from exc
                time.sleep(2**attempt)
                continue
            elapsed = time.monotonic() - started

            if resp.status_code == 401 and not refreshed:
                self._access_token(force=True)
                refreshed = True
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == 3:
                    raise BnetError(f"GET {path} failed: HTTP {resp.status_code}")
                time.sleep(2 ** (attempt + 1))
                continue
            if resp.status_code == 304:
                return FetchResult(304, None, if_modified_since, elapsed, 0)
            if resp.status_code == 404 and allow_404:
                return FetchResult(404, None, None, elapsed, 0)
            if resp.status_code != 200:
                raise BnetError(f"GET {path} ({namespace}): HTTP {resp.status_code} {resp.text[:200]}")
            data = resp.json()
            if not isinstance(data, dict):
                raise BnetError(f"GET {path}: expected a JSON object")
            return FetchResult(
                200,
                data,
                resp.headers.get("Last-Modified"),
                elapsed,
                len(resp.content),
                hashlib.sha256(resp.content).hexdigest(),
            )
        raise BnetError(f"GET {path} failed after retries")

    def _dynamic(self) -> str:
        return f"dynamic-forever-{self.region}"

    def ruleset_index(self) -> FetchResult:
        return self.get("/data/wow/ruleset/index", self._dynamic())

    def auction_house_index(self, ruleset_id: int) -> FetchResult:
        # The trailing slash is required; without it the route 404s.
        return self.get(f"/data/wow/ruleset/{ruleset_id}/auctions/", self._dynamic())

    def house_auctions(
        self, ruleset_id: int, house_id: int, if_modified_since: str | None = None
    ) -> FetchResult:
        return self.get(
            f"/data/wow/ruleset/{ruleset_id}/auctions/{house_id}",
            self._dynamic(),
            if_modified_since=if_modified_since,
        )

    def house_commodities(
        self, ruleset_id: int, house_id: int, if_modified_since: str | None = None
    ) -> FetchResult:
        return self.get(
            f"/data/wow/ruleset/{ruleset_id}/auctions/{house_id}/commodities",
            self._dynamic(),
            if_modified_since=if_modified_since,
            allow_404=True,
        )

    def item_name(self, item_id: int) -> str | None:
        for template in STATIC_FALLBACKS:
            result = self.get(
                f"/data/wow/item/{item_id}", template.format(region=self.region), allow_404=True
            )
            if result.data is not None:
                name = result.data.get("name")
                if isinstance(name, str):
                    return name
        return None
