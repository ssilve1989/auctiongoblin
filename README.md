# AuctionGoblin

Market analysis for the **WoW: Forever** auction house. It treats every item like a stock: what's its normal price, is it cheap or expensive right now, which way is it trending, how fast does it sell, and when in the day is it cheapest and dearest. From that it tells you what to **buy**, what to **sell**, what to **hold**, and when to **relist**.

It has two parts:

- **Collector app** (`auctiongoblin` / `auctiongoblin.exe`): a desktop window. Every hour it downloads your auction houses' full listings from the Battle.net API, keeps the history and runs the analysis. It then:
  - shows the **Market** dashboard with price charts and signals (also at <http://127.0.0.1:8765> in a browser);
  - writes the signals into the addon as `Data.lua`.
- **Addon** (`AuctionGoblin`):
  - Tooltips show the signal and the best hours to buy and sell.
  - A **Market** window lists the signals and advises on what's in your bags and on the auction house.
  - A **sniper** buys listings under value, one click each.

Jump to **[Install](#install)**. Research notes: [docs/research/forever-auction-house.md](docs/research/forever-auction-house.md).

## Install

You need three things: the **collector app**, the **addon**, and your own free **Battle.net API key**. The collector uses the key to download auction house data from Blizzard. Each player uses their own key; none is bundled with the app.

### 1. Download

From the [latest release](https://github.com/ssilve1989/auctiongoblin/releases/latest), download:

- `AuctionGoblin-addon.zip`
- the collector for your system: `auctiongoblin-windows-x64.exe` (Windows) or `auctiongoblin-macos-arm64` (Apple Silicon Mac)

The executables aren't code-signed, so your system will warn you the first time:

- **Windows:** SmartScreen says "Windows protected your PC". Click **More info**, then **Run anyway**.
- **macOS:** make the file executable and clear the quarantine flag, then double-click it (or right-click → **Open** the first time):
  ```sh
  chmod +x auctiongoblin-macos-arm64
  xattr -d com.apple.quarantine auctiongoblin-macos-arm64
  ```

You'd rather not run an unsigned binary? Run it from source instead (see [Development](#development)).

### 2. Install the addon

Unzip `AuctionGoblin-addon.zip` into `World of Warcraft/_forever_/Interface/AddOns/`, so you end up with `.../AddOns/AuctionGoblin/AuctionGoblin.toc`.

### 3. Get a Battle.net API key

The collector reads the official Battle.net Game Data API. Access is free, but each user needs their own API client (a client ID and a client secret):

1. Go to <https://developer.battle.net/login> and log in with your Battle.net account, then open **API Access**. Blizzard may ask you to accept the API terms, and it may require the Battle.net Authenticator on your account before you can create clients.
2. Click **Create Client** and fill in the form:
   - **Client name:** anything, e.g. `auctiongoblin`.
   - **Redirect URLs:** `http://localhost` (the collector doesn't use it, but the form may want one).
   - **Service URL / intended use** (if asked): anything honest, e.g. "personal auction house price tracker".
3. Save. The client's page shows its **Client ID** and **Client Secret**. Copy both.

Treat the secret like a password: don't post it in screenshots, issues or Discord. If it leaks, open the client on the portal and generate a new secret (or delete the client and create another). The collector polls a handful of houses about once an hour, far under Blizzard's rate limits.

### 4. First run

Double-click the collector. The first time, it opens on **Settings**:

1. Paste the client ID and secret.
2. Press **Load houses from Battle.net** and tick the auction houses to track.
3. Check that the addon folder points at `_forever_/Interface/AddOns/AuctionGoblin` (**Browse...** to pick it).
4. **Save**.

Leave the window open; closing it stops collecting. The **Collector** tab shows progress and the log. Each time new data arrives it rewrites the addon's `Data.lua`; type `/reload` in game to load it. Expect everything to show **NEW** for the first couple of days (see [Signals need history](#signals)).

**Where your settings live:** the client ID and secret are stored in plain text in `config.toml`, on your PC only:

| OS | Path |
|---|---|
| Windows | `%LOCALAPPDATA%\auctiongoblin\config.toml` |
| macOS | `~/Library/Application Support/auctiongoblin/config.toml` |
| Linux | `~/.config/auctiongoblin/config.toml` |

Set `AUCTIONGOBLIN_CONFIG` to use another file. You can also leave the ID and secret out of the file and set the `BNET_CLIENT_ID` and `BNET_CLIENT_SECRET` environment variables instead.

On Windows the exe is still a console program so the commands below print in a terminal; double-clicked, it hides its console window. On macOS, Finder opens the binary through Terminal as well as the window.

### Updates

The app checks the latest GitHub release when it starts and every 6 hours. With **Install automatically** on (the default) it downloads the new collector and addon, checks them against GitHub's SHA-256, swaps the executable, refreshes the addon files (keeping `Data.lua`) and restarts itself. It waits for a collection in progress to finish first. With it off, a banner offers **Install and restart**. `auctiongoblin update` does the same from a terminal, and `auctiongoblin update --check` only reports.

- **No token needed:** releases are public. The **GitHub token** setting is only for people who point `update_repo` at a private fork.
- **Rollback:** the previous executable stays next to the new one as `auctiongoblin.exe.old` until the new version starts. To roll back, close the app, delete the exe and rename the `.old` file back.
- **First time:** 0.3.0 and earlier can't update themselves. Download the first release that has the app once by hand; it updates itself from then on.
- **Not on source checkouts:** running from source only reports updates; use `git pull`.

## Signals

| Signal | Meaning |
|---|---|
| **BUY** | Price is well under its normal level (at least 1.5 robust deviations below the 7-day median), the item still sells at least once a day, it isn't trending down more than 3%/day, and buying clears your per-purchase profit minimum after the AH cut. |
| **SELL** | Price is at least 10% and 1 deviation above normal. List what you hold now. |
| **HOLD** | Price is at least 10% under normal but not falling. Don't sell into the dip. |
| **AVOID** | Barely selling, falling 8%/day or more, or depressed *and* still falling 3%/day or more. Don't buy. If you hold some, don't wait for a recovery. |
| **FAIR** | Nothing unusual. |
| **NEW** | Under 48 hours of history. |

**Signals need history.** The waits count hours actually collected, so a PC that's off at night takes longer:
- Until then, everything shows **NEW**.
- Buy, sell and hold signals: after 48 collected hours.
- Hour-of-day patterns: after 7 days with data. Only the hours your PC was collecting appear.
- Backtest: meaningful after a couple of weeks.

**The backtest is the reality check.** It replays the exact BUY rule over your stored history, seeing only the data available at each point. It then checks whether the typical price over the following 3 days beat the buy price after the cut. The dashboard header and the Market window show its hit rate. Until it has at least 10 signals, treat BUY signals as unvalidated. SELL, HOLD and the relist advice are not backtested.

**Relist advice is conservative.**
- Cancelling an auction loses the deposit. The addon only suggests cancel-and-relist when the gain covers the deposit plus your minimum profit.
- For items it can't get the deposit from the client, it estimates it with the classic rule. That rule is not yet confirmed on Forever.
- Advice on your listings is switched off when the data is more than 3 hours old.
- `Data.lua` is only read at login or `/reload`.

## Dashboard

While `auctiongoblin` is running, open <http://127.0.0.1:8765>.
- **Overview:** pick a house, filter by signal, search, and sort any column.
- **Item view:** click an item for its 14-day price chart (market, cheapest, normal and buy-below lines), units listed, units sold per day, the price-by-hour pattern in your local time, and plain-language advice.
- **Flip and Hold:** the Market page has two views. **Flip** is the signal table above, with the capital a buy needs (the cheapest listings under the buy limit, up to two days of sales), the days it takes to sell and the expected profit. **Hold** is for buying and holding for 3 or 7 days; see below.
- **Serving only:** `auctiongoblin dashboard` serves stored data without collecting.
- **Locked to your PC:** it listens on 127.0.0.1 only, so nothing outside your PC can reach it.

## In game

- Item tooltips show market value with confidence, minimum buyout, quantity listed and sales per day.
- The sniper opens with the auction house (`/ag sniper` toggles it). Drag it to move it; the position is remembered.
  - Settings row: **Min profit** per purchase (default `1g`; accepts `1g`, `1g50s`, `75s`, `2.5`), **Margin %** under resale, **Min confidence %**, and **Vendor flips**.
  - **Scan** reads the cheapest price of every item. Results stream in without stalling the game, and the button changes to **Stop** while scanning.
  - Columns: price, resale (market minus the AH cut, or vendor price marked `v`), profit each, and *up to* (if every listed unit were at that price). Click a header to sort, hover a row for the item tooltip, scroll with the mouse wheel.
  - Click a row to load its listings. The panel below shows the item's market data and the most you should pay. **Buy** is enabled only when the real purchase clears your minimum profit; commodities need Buy, then Confirm.
- **Market window** (`/ag market`, or the Market button on the sniper):
  - **Signals:** BUY / SELL / HOLD lists with cheapest, normal, % vs normal, trend and target price. At the auction house, click a row to load it in the sniper.
  - **Sorting:** click a column header to sort either tab by it, again to reverse, and a third time to go back to the default order. The choice is saved per tab.
  - **My items:** reads your bags and, at the auction house, your own auctions. For each item it says what to do: *sell now*, *hold*, *relist at the lowest price* (you were undercut), *cancel and relist later* (listed under normal while prices are depressed), or *underpriced, relist higher*. It also shows what you paid for anything bought through the sniper.
- Slash commands: `/ag` (status), `/ag market`, `/ag house <id>`, `/ag minprofit 1g`, `/ag margin 15`, `/ag conf 40`, `/ag vendor on|off`.

## Collector commands

| Command | What it does |
|---|---|
| `auctiongoblin` | The packaged app opens its window (same as `auctiongoblin gui`). From source it runs headless as before, creating the config on first run. |
| `auctiongoblin update` | Installs the latest release (collector and addon). `--check` only reports. |
| `auctiongoblin probe` | Checks the Battle.net routes and shows what comes back. Run this first. |
| `auctiongoblin houses` | Lists auction house IDs. |
| `auctiongoblin run` | No window: collects every `poll_minutes`, exports `Data.lua`, serves the dashboard and self-updates if `auto_update` is on. After an update the new version carries on in the same terminal. |
| `auctiongoblin collect` | Collects and exports once. |
| `auctiongoblin deals` | Prints current below-market listings, with item names. |
| `auctiongoblin status` | Shows how much history has been collected. |
| `auctiongoblin signals` | Prints the strongest BUY and SELL signals. |
| `auctiongoblin backtest` | Shows how the BUY rule would have done on your history. |
| `auctiongoblin dashboard` | Serves the dashboard without collecting. |

## Development

To run from source, clone the repo and use the commands below; `mise run collector` takes the same commands as the app. Tools are pinned and installed with [mise](https://mise.jdx.dev); Python dependencies come through uv.

```sh
mise install           # python + uv
mise run install       # uv sync into .venv, enable the pre-commit hook
mise run test
mise run lint          # ruff + Lua syntax check
mise run build         # dist/auctiongoblin(.exe) via PyInstaller (builds for the current OS only)
mise run addon-zip     # dist/AuctionGoblin-addon.zip
mise run install-addon # copy the addon into your local Forever AddOns folder (keeps Data.lua)
mise run collector -- probe
```

On Windows the addon installer also runs without mise or Python, and removes files the repo no longer has (`Data.lua` is always kept). It finds the WoW folder itself; pass `-WowPath` if yours is somewhere unusual:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-addon.ps1 [-WowPath "D:\Games\World of Warcraft"]
```

Tests don't run in CI. `mise run install` enables a pre-commit hook (`.githooks/pre-commit`) that runs lint and the test suite before every commit; skip it in an emergency with `git commit --no-verify`. CI (`.github/workflows/release.yml`) only builds, and only when you start it by hand: the Windows and macOS executables (each smoke-tested by launching it) and the addon zip. To release, push a `v*` tag, then run `gh workflow run build --ref v1.2.3`; the build is attached to a GitHub Release for that tag. Run against a branch, it builds without releasing.

## Hold view

The Hold view looks for items likely to rise over the next 3 or 7 days, using daily price history.

- **History backfill:** your collector only sees the hours it runs. So, once a day, the collector fetches about 35 days of daily history per house from [Umbral Market](https://umbralmarket.com/forever) (US and EU only; one request per house). Umbral's numbers match ours for the same hours. Their terms require the "Data by Umbral Market" link the dashboard shows. Turn the backfill off in Settings.
- **Two strategies, fixed in advance:** **dip** (well under its own 14-day normal and not sliding) and **momentum** (rising for a week, not yet stretched, supply not flooding in). Items under 50s, with fewer than 3 units listed, missing on recent days, or swinging wildly day to day are left out. Their "moves" are single listings, not markets.
- **Validated as you'd trade it:** every past day, buy the top 20 picks at market value, then sell 3 or 7 days later. Each sale pays the AH cut, a 2% undercut and 1% for relisting. Results are compared with the whole house's move over the same days. The range comes from resampling whole runs of days, because items on the same day move together. A strategy is **validated** only if the low end of its 90% range is above zero, it beat the market, and at least half its picks made money. Otherwise its picks are hidden unless you tick "Show unvalidated strategies".
- **7-day holds are experimental:** 35 days of history hold only a few independent 7-day periods.
- **Liquidity:** sales per day come from your own collector once it has watched a full day, otherwise from [auctionhouse.tk.gg](https://auctionhouse.tk.gg/) for the top 20 candidates (one request per item, cached for an hour). Candidates with unknown sales, or selling under 1 a day, are hidden. A position is at most a quarter of what sells over the holding period.
- **Risk columns:** volatility (day-to-day swings), the item's own worst-10% result over the holding period, and the strategy's worst-10% result.

## How the numbers work

- **Snapshot market price:** the quantity-weighted mean of the cheapest 15% of units listed. A single troll listing can't move it.
- **Market value:** a 14-day average of snapshot market prices, weighted toward recent data (3-day half-life).
- **Sales per day:** inferred sales divided by the hours your collector actually watched (gaps over 3 hours don't count), never by less than a day.
- **Sales:** inferred by comparing hourly snapshots. A listing that disappears while it still had LONG/VERY_LONG time left counts as sold, and so do partial buys from commodity stacks. The API can't tell a sale from a cancellation, so heavily reposted items overcount.
- **Confidence:** amount of history × price stability × evidence that the item sells. Market values need several hours of history to pass the default 0.4, and about a day to be solid.
- **Profit:** resale × (1 − cut) − price. The cut is 5% on faction houses and 15% on Blackwater. Deposits are ignored because Forever's deposit rules are still unconfirmed.

## Known gaps

- The Battle.net routes for Forever are community-documented. Run `probe` to confirm them.
- The addon's auction house calls (browse scan, search, buy) follow the modern API but haven't been tested on the Forever client yet.
- Gear with random suffixes ("of the Eagle") is priced per base item ID, so suffixes are mixed together.
