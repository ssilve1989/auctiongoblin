-- AuctionGoblin core: settings, price lookups, deal maths, slash commands.
local addonName, ns = ...

local SETTINGS_VERSION = 2

ns.defaults = {
  settingsVersion = SETTINGS_VERSION,
  house = nil,          -- auction house ID to read prices for (nil = first in Data.lua)
  minConfidence = 0.4,  -- ignore market values we are less sure of than this
  margin = 0.15,        -- buy only at least this far under resale value (after the AH cut)
  minProfit = 10000,    -- copper of profit per purchase (one auction, or one commodity buy)
  vendorFlips = true,   -- also flag listings below what a vendor pays
  position = nil,       -- sniper window position once dragged
}

local function copyDefaults(target, defaults)
  for key, value in pairs(defaults) do
    if target[key] == nil then
      target[key] = value
    end
  end
end

local function migrate(db)
  if (db.settingsVersion or 1) < 2 then
    -- v1 stored minProfit as copper per unit (default 1s); it is now per purchase.
    db.minProfit = ns.defaults.minProfit
  end
  db.settingsVersion = SETTINGS_VERSION
end

local function msg(text)
  print("|cff33ff99AuctionGoblin|r: " .. text)
end
ns.msg = msg

-- The house table currently selected, or nil if no collector data is loaded.
function ns.House()
  local data = AuctionGoblinData
  if type(data) ~= "table" or type(data.houses) ~= "table" then
    return nil, nil
  end
  local wanted = ns.db and ns.db.house
  if wanted and data.houses[wanted] then
    return data.houses[wanted], wanted
  end
  local firstID, first
  for id, house in pairs(data.houses) do
    if not firstID or id < firstID then
      firstID, first = id, house
    end
  end
  return first, firstID
end

-- Raw collector row { market, minBuyout, quantity, soldPerDay, confidence } or nil.
-- Returned as-is (no copy) because the sniper calls this for thousands of items.
function ns.Row(itemID)
  local house = ns.House()
  local items = house and house.items
  return items and items[itemID]
end

function ns.GetValue(itemID)
  local row = ns.Row(itemID)
  if not row then
    return nil
  end
  return {
    market = row[1],
    minBuyout = row[2],
    quantity = row[3],
    soldPerDay = row[4],
    confidence = row[5],
  }
end

ns.ACTIONS = { [0] = "NEW", [1] = "BUY", [2] = "SELL", [3] = "HOLD", [4] = "AVOID", [5] = "FAIR" }
ns.ACTION_COLORS = {
  NEW = "ff9aa0a6", BUY = "ff3fbf7f", SELL = "ffe0655a", HOLD = "ffe3b341", AVOID = "ff8b929c", FAIR = "ff5b9bd5",
}

-- Trend signal from the collector, or nil if this item has none (older Data.lua or stale).
function ns.Signal(itemID)
  local row = ns.Row(itemID)
  if not row or not row[6] then
    return nil
  end
  return {
    action = ns.ACTIONS[row[6]] or "NEW",
    market = row[1],
    minBuyout = row[2],
    soldPerDay = row[4],
    fair = row[7],
    buyBelow = row[8],
    sellAt = row[9],
    z = row[10] / 100,
    trendPctDay = row[11] / 10,
    bestBuyHour = row[12] >= 0 and row[12] or nil,
    bestSellHour = row[13] >= 0 and row[13] or nil,
  }
end

function ns.ColoredAction(action)
  return "|c" .. (ns.ACTION_COLORS[action] or "ffffffff") .. action .. "|r"
end

-- UTC hour from the collector -> the player's local hour.
function ns.LocalHour(utcHour)
  if not utcHour then
    return nil
  end
  local offset = 0
  if date and time then
    -- date("!*t") has isdst=false, so time() would read it as standard time and the
    -- offset would be an hour off in summer; copy the local DST flag across.
    local now = time()
    local utc = date("!*t", now)
    utc.isdst = date("*t", now).isdst
    offset = math.floor((now - time(utc)) / 3600 + 0.5)
  end
  return (utcHour + offset) % 24
end

function ns.PercentVsNormal(signal)
  if not signal or not signal.fair or signal.fair == 0 then
    return 0
  end
  return (signal.market / signal.fair - 1) * 100
end

-- What to do with an item you own: returns a short verdict and a suggested unit price.
-- `listedUnit` is your own auction's unit price if you have one up, else nil.
-- Signals older than this are too stale to justify cancelling and relisting.
ns.STALE_HOURS = 3

-- Rough deposit lost by cancelling. Uses the client's own figure for commodities when it
-- has one; otherwise assumes a 48h listing at 15% of vendor price per 12h (the classic
-- rule, unconfirmed on Forever), so it errs towards keeping the listing.
function ns.EstimatedDeposit(itemID, quantity)
  local AH = C_AuctionHouse
  if AH and AH.CalculateCommodityDeposit then
    local ok, deposit = pcall(AH.CalculateCommodityDeposit, itemID, 3, quantity)
    if ok and type(deposit) == "number" then
      return deposit
    end
  end
  local vendor = ns.VendorPrice(itemID, true) or 0
  return math.floor(vendor * 0.6) * quantity
end

-- Advice for an item you hold (listedUnit nil) or have listed at listedUnit each.
-- Returns verdict text and the price it suggests, or nil.
function ns.Recommend(itemID, listedUnit, quantity)
  local s = ns.Signal(itemID)
  if not s then
    local row = ns.Row(itemID)
    if row then
      return "List near market", row[1]
    end
    return "No data", nil
  end
  local vs = ns.PercentVsNormal(s)
  if listedUnit then
    local age = ns.DataAgeHours()
    if age and age > ns.STALE_HOURS then
      return string.format("Keep listed (prices %.0fh old)", age), listedUnit
    end
    quantity = quantity or 1
    local keep = 1 - ns.Cut()
    local deposit = ns.EstimatedDeposit(itemID, quantity)
    -- A cancel only pays if relisting gains more than the deposit plus the profit minimum.
    local function worthRelisting(newUnit)
      return (newUnit - listedUnit) * quantity * keep - deposit >= ns.db.minProfit
    end
    if s.action == "HOLD" and listedUnit < s.fair and worthRelisting(s.fair) then
      return string.format("Cancel: price is %.0f%% low; relist at normal later", -vs), s.fair
    end
    if s.minBuyout < listedUnit and s.minBuyout >= s.fair * 0.95 then
      -- Relisting lower earns less per unit; it only buys a place at the front of the
      -- queue. Worth it when the deposit is small next to what the listing is worth.
      local value = s.minBuyout * quantity * keep
      if deposit <= ns.db.minProfit and deposit <= value * 0.05 then
        return "Undercut: cancel and relist at the lowest price", s.minBuyout
      end
      return string.format("Undercut, but cancelling costs ~%s deposit: keep listed", ns.Money(deposit)), listedUnit
    end
    if listedUnit < s.fair * 0.9 and s.action ~= "HOLD" and s.action ~= "AVOID" and worthRelisting(s.sellAt) then
      return "Underpriced: cancel and relist higher", s.sellAt
    end
    return "Keep listed", listedUnit
  end
  if s.action == "SELL" then
    return string.format("Sell now: %.0f%% above normal", vs), s.sellAt
  elseif s.action == "HOLD" or s.action == "BUY" then
    return string.format("Hold: price %.0f%% under normal", -vs), s.fair
  elseif s.action == "AVOID" then
    return "Sell soon: falling or barely selling", s.minBuyout
  elseif s.action == "NEW" then
    return "Not enough history yet", s.sellAt
  end
  return "List at normal price", s.sellAt
end

-- Purchases made through the sniper, for cost basis. Kept as running totals per item.
function ns.RecordPurchase(itemID, quantity, totalCost)
  ns.db.purchases = ns.db.purchases or {}
  local entry = ns.db.purchases[itemID] or { quantity = 0, cost = 0 }
  entry.quantity = entry.quantity + quantity
  entry.cost = entry.cost + totalCost
  entry.last = time and time() or nil
  ns.db.purchases[itemID] = entry
end

function ns.AverageCost(itemID)
  local entry = ns.db.purchases and ns.db.purchases[itemID]
  if not entry or entry.quantity <= 0 then
    return nil
  end
  return math.floor(entry.cost / entry.quantity)
end

function ns.Cut()
  local house = ns.House()
  return (house and house.cut) or 0.05
end

-- Vendor sell price. With cachedOnly, returns nil instead of making the client fetch
-- item data from the server: doing that for thousands of scan results lags the game.
function ns.VendorPrice(itemID, cachedOnly)
  if cachedOnly and C_Item and C_Item.IsItemDataCachedByID and not C_Item.IsItemDataCachedByID(itemID) then
    return nil
  end
  local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
  if not getInfo then
    return nil
  end
  local sellPrice = select(11, getInfo(itemID))
  if sellPrice and sellPrice > 0 then
    return sellPrice
  end
  return nil
end

-- What one unit is worth to us: resale after the AH cut, or vendor price if higher.
-- Returns resale, maxBuy (highest unit price worth paying), reason; nil if unknown.
function ns.Evaluate(itemID, cachedOnly)
  local resale, maxBuy, reason
  local row = ns.Row(itemID)
  if row and row[5] >= ns.db.minConfidence then
    resale = math.floor(row[1] * (1 - ns.Cut()))
    maxBuy, reason = math.floor(resale * (1 - ns.db.margin)), "market"
  end
  if ns.db.vendorFlips then
    local vendor = ns.VendorPrice(itemID, cachedOnly)
    if vendor and (not resale or vendor > resale) then
      resale = vendor
      if not maxBuy or vendor - 1 > maxBuy then
        maxBuy, reason = vendor - 1, "vendor"
      end
    end
  end
  return resale, maxBuy, reason
end

function ns.Money(copper)
  if not copper then
    return "-"
  end
  if copper < 0 then
    return "-" .. ns.Money(-copper)
  end
  if GetMoneyString then
    return GetMoneyString(copper, true)
  end
  local gold = math.floor(copper / 10000)
  local silver = math.floor((copper % 10000) / 100)
  return string.format("%dg %02ds %02dc", gold, silver, copper % 100)
end

-- Short text form for edit boxes: 10000 -> "1g", 15050 -> "1g50s50c".
function ns.MoneyText(copper)
  local gold = math.floor(copper / 10000)
  local silver = math.floor((copper % 10000) / 100)
  local c = copper % 100
  local text = ""
  if gold > 0 then
    text = text .. gold .. "g"
  end
  if silver > 0 then
    text = text .. silver .. "s"
  end
  if c > 0 or text == "" then
    text = text .. c .. "c"
  end
  return text
end

-- "1g", "1g50s", "75s", "20c", "1.5" (gold) -> copper; nil if unreadable.
function ns.ParseMoney(text)
  text = string.lower((string.gsub(text or "", "%s+", "")))
  if text == "" then
    return nil
  end
  local plain = tonumber(text)
  if plain then
    return math.floor(plain * 10000 + 0.5)
  end
  local total, matched = 0, false
  for amount, unit in string.gmatch(text, "([%d%.]+)([gsc])") do
    local value = tonumber(amount)
    if not value then
      return nil
    end
    total = total + value * ((unit == "g" and 10000) or (unit == "s" and 100) or 1)
    matched = true
  end
  local leftover = string.gsub(text, "[%d%.]+[gsc]", "")
  if not matched or leftover ~= "" then
    return nil
  end
  return math.floor(total + 0.5)
end

-- Age of the prices themselves: the newest snapshot behind the selected house, not when
-- Data.lua was written (the collector re-exports old data at startup).
function ns.DataAgeHours()
  local data = AuctionGoblinData
  if type(data) ~= "table" or not GetServerTime then
    return nil
  end
  local house = ns.House()
  local stamp = (house and house.dataTime) or data.generated
  if not stamp then
    return nil
  end
  return (GetServerTime() - stamp) / 3600
end

-- Called whenever a setting changes so open windows can re-filter.
function ns.SettingsChanged()
  if ns.OnSettingsChanged then
    ns.OnSettingsChanged()
  end
end

local function status()
  local house, houseID = ns.House()
  if not house then
    msg("no price data loaded. Run the auctiongoblin collector, then /reload.")
  else
    local count = 0
    for _ in pairs(house.items or {}) do
      count = count + 1
    end
    local age = ns.DataAgeHours()
    msg(string.format("house %d (%s): %d items, data %s old.", houseID, house.name or "?", count,
      age and string.format("%.1fh", age) or "?"))
  end
  msg(string.format("min profit %s per purchase, margin %d%%, min confidence %d%%, vendor flips %s, cut %d%%",
    ns.Money(ns.db.minProfit), ns.db.margin * 100, ns.db.minConfidence * 100,
    ns.db.vendorFlips and "on" or "off", ns.Cut() * 100))
end

local function listHouses()
  local data = AuctionGoblinData
  if type(data) ~= "table" or type(data.houses) ~= "table" then
    msg("no price data loaded.")
    return
  end
  for id, house in pairs(data.houses) do
    msg(string.format("%d: %s (cut %d%%)", id, house.name or "?", (house.cut or 0) * 100))
  end
end

local function usage()
  msg("/ag status | market | sniper | house [id] | minprofit <1g50s> | margin <percent> | conf <percent> | vendor on/off")
end

SLASH_AUCTIONGOBLIN1 = "/ag"
SLASH_AUCTIONGOBLIN2 = "/auctiongoblin"
SlashCmdList.AUCTIONGOBLIN = function(input)
  local command, arg = string.match(input or "", "^%s*(%S*)%s*(.-)%s*$")
  command = string.lower(command or "")
  local number = tonumber(arg)
  if command == "house" then
    if not number then
      listHouses()
      return
    end
    ns.db.house = number
  elseif command == "minprofit" and ns.ParseMoney(arg) then
    ns.db.minProfit = ns.ParseMoney(arg)
  elseif command == "margin" and number then
    ns.db.margin = math.max(0, math.min(number, 90)) / 100
  elseif command == "conf" and number then
    -- accept 40 or 0.4
    ns.db.minConfidence = math.max(0, math.min(number > 1 and number / 100 or number, 1))
  elseif command == "vendor" and (arg == "on" or arg == "off") then
    ns.db.vendorFlips = arg == "on"
  elseif command == "sniper" then
    if ns.ToggleSniper then
      ns.ToggleSniper()
    end
    return
  elseif command == "market" then
    if ns.ToggleMarket then
      ns.ToggleMarket()
    end
    return
  elseif command ~= "" and command ~= "status" then
    usage()
    return
  end
  if command ~= "" and command ~= "status" then
    ns.SettingsChanged()
  end
  status()
end

local loader = CreateFrame("Frame")
loader:RegisterEvent("ADDON_LOADED")
loader:SetScript("OnEvent", function(self, _, name)
  if name ~= addonName then
    return
  end
  AuctionGoblinDB = AuctionGoblinDB or {}
  migrate(AuctionGoblinDB)
  copyDefaults(AuctionGoblinDB, ns.defaults)
  ns.db = AuctionGoblinDB
  self:UnregisterEvent("ADDON_LOADED")

  local age = ns.DataAgeHours()
  if not ns.House() then
    msg("no price data yet. Run the auctiongoblin collector, then /reload.")
  elseif age and age > 6 then
    msg(string.format("price data is %.0f hours old. Is the collector running?", age))
  end
end)
