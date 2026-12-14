# auctionwhore

An auction house deal finder for **WoW: Forever**, in two parts:

- **Collector** (`auctionwhore` / `auctionwhore.exe`): every hour it downloads your auction houses' full listings from the Battle.net API, keeps the history, and estimates a market value, sales per day and a confidence score for each item. It writes the results into the addon as `Data.lua`.
- **Addon** (`AuctionWhore`): adds market value to item tooltips, and opens a sniper next to the auction house. The sniper finds listings below **market value**, not just below vendor price, and buys them one click at a time.

On Forever, TSM's sniper shows nearly everything at 100%. The likely cause (not yet confirmed) is that TSM has no market data for Forever and falls back to vendor price. This project's edge is real market values built from your own house's history. Research notes: [docs/research/forever-auction-house.md](docs/research/forever-auction-house.md).

## Install (players)

1. Download the latest release: `AuctionWhore-addon.zip` plus `auctionwhore-windows-x64.exe` (or `auctionwhore-macos-arm64`).
2. Unzip the addon into `World of Warcraft/_forever_/Interface/AddOns/`.
3. Create a Battle.net API client at <https://develop.battle.net/access/clients>. Any name works, and the redirect URL can be `http://localhost`.
4. Run the collector once. It creates a config file and prints where it is. Fill in `client_id`, `client_secret` and `house_ids` (run `auctionwhore houses` to see them). Check that `addon_dir` points at the addon folder.
5. Run the collector again and leave it running. Each time new data arrives it rewrites `Data.lua`; type `/reload` in game to load it.

Market values need several hours of history before their confidence passes the default 0.4, and about a day before they're solid.

## In game

- Item tooltips show market value with confidence, minimum buyout, quantity listed and sales per day.
- The sniper opens with the auction house (`/aw sniper` toggles it). Drag it to move it; the position is remembered.
  - Settings row: **Min profit** per purchase (default `1g`; accepts `1g`, `1g50s`, `75s`, `2.5`), **Margin %** under resale, **Min confidence %**, and **Vendor flips**.
  - **Scan** reads the cheapest price of every item. Results stream in without stalling the game, and the button changes to **Stop** while scanning.
  - Columns: price, resale (market minus the AH cut, or vendor price marked `v`), profit each, and *up to* (if every listed unit were at that price). Click a header to sort, hover a row for the item tooltip, scroll with the mouse wheel.
  - Click a row to load its listings. The panel below shows the item's market data and the most you should pay. **Buy** is enabled only when the real purchase clears your minimum profit; commodities need Buy, then Confirm.
- Slash commands: `/aw` (status), `/aw house <id>`, `/aw minprofit 1g`, `/aw margin 15`, `/aw conf 40`, `/aw vendor on|off`.

## Collector commands

| Command | What it does |
|---|---|
| `auctionwhore` | First run: creates config. Afterwards: same as `run`. |
| `auctionwhore probe` | Checks the Battle.net routes and shows what comes back. Run this first. |
| `auctionwhore houses` | Lists auction house IDs. |
| `auctionwhore run` | Collects every `poll_minutes` and exports `Data.lua`. |
| `auctionwhore collect` | Collects and exports once. |
| `auctionwhore deals` | Prints current below-market listings, with item names. |
| `auctionwhore status` | Shows how much history has been collected. |

## Development

Tools are pinned and installed with [mise](https://mise.jdx.dev); Python dependencies come through uv.

```sh
mise install           # python + uv
mise run install       # uv sync into .venv
mise run test
mise run lint          # ruff + Lua syntax check
mise run build         # dist/auctionwhore(.exe) via PyInstaller (builds for the current OS only)
mise run addon-zip     # dist/AuctionWhore-addon.zip
mise run install-addon # copy the addon into your local Forever AddOns folder (keeps Data.lua)
mise run collector -- probe
```

CI (`.github/workflows/release.yml`) tests every push. It builds the Windows and macOS executables plus the addon zip, and attaches them to a GitHub Release when you push a `v*` tag.

## How the numbers work

- **Snapshot market price:** the quantity-weighted mean of the cheapest 15% of units listed. A single troll listing can't move it.
- **Market value:** a 14-day average of snapshot market prices, weighted toward recent data (3-day half-life).
- **Sales:** inferred by comparing hourly snapshots. A listing that disappears while it still had LONG/VERY_LONG time left counts as sold, and so do partial buys from commodity stacks. The API can't tell a sale from a cancellation, so heavily reposted items overcount.
- **Confidence:** amount of history × price stability × evidence that the item sells.
- **Profit:** resale × (1 − cut) − price. The cut is 5% on faction houses and 15% on Blackwater. Deposits are ignored because Forever's deposit rules are still unconfirmed.

## Known gaps

- The Battle.net routes for Forever are community-documented. Run `probe` to confirm them.
- The addon's auction house calls (browse scan, search, buy) follow the modern API but haven't been tested on the Forever client yet.
- Gear with random suffixes ("of the Eagle") is priced per base item ID, so suffixes are mixed together.
