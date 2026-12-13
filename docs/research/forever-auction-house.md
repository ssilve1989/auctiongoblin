# WoW: Forever auction house research

Researched 2026-12-13. Nearly all of this comes from community probes, not Blizzard documentation. Confidence is marked per item.

## Key finding: the full auction house is available outside the game

The Battle.net Game Data API serves Forever's whole auction house: every listing in every house, refreshed about once an hour. No in-game scanning or game throttle is involved. (Medium-high confidence: several independent projects use it.)

- **Namespaces:** `dynamic-forever-{us,eu,kr,tw}` (auctions), `static-forever-{region}` (items), `profile-forever-{region}`. CN is not covered.
- **No realms.** The realm index returns 404. Forever uses *rulesets* instead: `/data/wow/ruleset/index`, `/data/wow/ruleset/{id}`.
  - EU/US: 1 PvP, 2 Normal, 3 RP, 15 RP-PvP. KR/TW: 1 and 2. One source also names 4 Hardcore (conflict).
  - "Every ruleset currently lists the same houses with identical auctions."
- **Routes:**
  - `GET /data/wow/ruleset/{id}/auctions/` lists the houses. **The trailing slash is required.**
  - `GET /data/wow/ruleset/{id}/auctions/{houseId}` returns `{ id, name, auctions, commodities, ruleset }`.
  - `GET /data/wow/ruleset/{id}/auctions/{houseId}/commodities` returns `{ auctions: [{ id, item, quantity, unit_price, time_left }] }`.
  - The old `/data/wow/auctions/commodities` returns 404.
- **Houses:** 15 per region. Alliance 110/111/112/119/123, Horde 113/114/115/120/124, Blackwater (neutral) 116/117/118/121/125. Houses 112/115/118 have no `auctions` field (possibly Hardcore; conflict between sources).
- **Item listing shape:** `id`, `item{id, context, bonus_lists, modifiers}`, `buyout` (optional, since some listings are bid-only), `bid` (optional), `quantity`, `time_left`.
- **Size:** busiest houses have 50–68k listings, about 9 MB per response.
- **Refresh:** about hourly. One collector polls every 20 minutes. Last-Modified/ETag behaviour is undocumented, so test it.
- **Auth:** OAuth client credentials from develop.battle.net.
- **Item metadata gaps:** about 43% of item IDs seen on the AH return 404 from `static-forever`. Fall back to the Classic Era and then the retail namespaces.
- **No sale data.** Sales must be inferred by comparing consecutive snapshots.

## In-game API (Forever client, interface 16001)

- Uses the modern `C_AuctionHouse` API. Legacy `QueryAuctionItems`/`GetAuctionItemInfo` and `AuctionFrame` don't exist. `GetItemInfo` is not a global (use `C_Item.GetItemInfo`).
- **`ReplicateItems()` doesn't work:** one probe got no `REPLICATE_ITEM_LIST_UPDATE` and no data. On retail it is throttled to once per 15 minutes per account.
- `SendBrowseQuery` works (500 results per page), but it returns only the **cheapest price per item**, not individual listings.
- `SendSearchQuery`/`GetItemSearchResultInfo`, `PlaceBid` and the commodity search events exist, but nobody has tested them on Forever.
- Queries are throttled (`AUCTION_HOUSE_THROTTLED_SYSTEM_READY`). The exact limits haven't been measured.
- Buying needs one hardware click per auction, so no automation is possible.
- Addons cannot make network calls, so outside data has to arrive as a generated Lua file loaded through the addon's SavedVariables or TOC.

## Fees and rules (low confidence, conflicting sources)

- AH cut: **5% on faction houses, 15% on Blackwater.**
- Deposit: either 15% of vendor price per unit, or Classic rates of 5/20/60% of vendor price for 2/8/24h listings.
- Durations: 2/8/24h or 12/24/48h.
- The "matching the lowest price is enough" rule comes only from ForeverSell's description. Unverified.

## TSM on Forever

- TSM 4.15.8 (18 Nov 2026) supports the Forever client.
- Sources disagree on whether the TSM desktop app supplies Forever prices. Without the app, TSM prices only from your own scans. Combined with the broken `ReplicateItems`, that probably explains the user's report that the sniper's percentages sit at 100% of vendor value.

## Competitors already using the Battle.net data

Umbral Market (website plus price API), Forever Profiteer and LifeOnAzeroth (desktop apps that refresh hourly), Naowh Forever (ships a price table with each release), and DioMenuzzo/wow-forever-auction-house-tracker (open-source Python, FastAPI and React).

Umbral's staleness measurement: on big houses a 1-hour-old price is off by about 3%, a 1-day-old one by about 8%. On small houses a day-old price is off by more than 10% about 70% of the time.

## Open questions to settle in game

1. Which house(s) can one character use? Are the five houses per faction separate markets, and can a character reach several of them? If prices differ across houses, that's an arbitrage opportunity.
2. Does `/tsm price <item> dbmarket` return a value? (Tests the desktop-app question.)
3. Real deposit and duration numbers, read from an actual posting.
4. Does `SendSearchQuery` return individual listings, and how fast can it be repeated?
5. How fresh is the API data, measured by comparing it with what the game shows?

## Sources

- https://us.forums.blizzard.com/en/blizzard/t/wow-forever-api-what-works-so-far-plus-a-ts-client/60334
- https://github.com/DioMenuzzo/wow-forever-auction-house-tracker
- https://github.com/miklund/scrooge
- https://github.com/edloidas/wow-artisan/issues/1
- https://github.com/Babo96/tradepost/releases/tag/v0.2.22
- https://github.com/PonchoAndy/DayTrader/issues/136
- https://github.com/jkc-be/goldbook/issues/67
- https://wowfah.com/guides/tsm-wow-forever
- https://umbralmarket.com/forever/addons
- https://warcraft.wiki.gg/wiki/API:C_AuctionHouse.ReplicateItems
- https://en.wikipedia.org/wiki/World_of_Warcraft:_Forever
