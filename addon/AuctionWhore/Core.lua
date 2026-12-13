-- AuctionWhore core: settings, price lookups, slash commands.
local addonName, ns = ...

ns.defaults = {
  house = nil,          -- auction house ID to read prices for (nil = first in Data.lua)
  minConfidence = 0.4,  -- ignore market values we are less sure of than this
  margin = 0.15,        -- buy only at least this far under market value (after the AH cut)
  minProfit = 100,      -- copper of profit per unit before something counts as a deal
}

local function copyDefaults(target, defaults)
  for key, value in pairs(defaults) do
    if target[key] == nil then
      target[key] = value
    end
  end
end

local function msg(text)
  print("|cff33ff99AuctionWhore|r: " .. text)
end
ns.msg = msg

function ns.Data()
  return AuctionWhoreData
end

-- The house table currently selected, or nil if no collector data is loaded.
function ns.House()
  local data = AuctionWhoreData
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

-- Returns a table describing the item's market, or nil if the collector has never seen it.
function ns.GetValue(itemID)
  local house = ns.House()
  local row = house and house.items and house.items[itemID]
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

function ns.Cut()
  local house = ns.House()
  return (house and house.cut) or 0.05
end

function ns.VendorPrice(itemID)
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

-- Highest price per unit worth paying, and why. nil if the item is not worth buying.
function ns.MaxBuyPrice(itemID)
  local best, reason
  local value = ns.GetValue(itemID)
  if value and value.confidence >= ns.db.minConfidence then
    local resale = math.floor(value.market * (1 - ns.Cut()) * (1 - ns.db.margin))
    if value.market * (1 - ns.Cut()) - resale >= ns.db.minProfit then
      best, reason = resale, "market"
    end
  end
  local vendor = ns.VendorPrice(itemID)
  if vendor and (not best or vendor - 1 > best) then
    best, reason = vendor - 1, "vendor"
  end
  return best, reason
end

-- Profit per unit if bought at price and resold (or vendored).
function ns.ProfitPerUnit(itemID, price)
  local value = ns.GetValue(itemID)
  local resale = 0
  if value and value.confidence >= ns.db.minConfidence then
    resale = math.floor(value.market * (1 - ns.Cut()))
  end
  local vendor = ns.VendorPrice(itemID) or 0
  return math.max(resale, vendor) - price
end

function ns.Money(copper)
  if not copper then
    return "-"
  end
  if GetMoneyString then
    return GetMoneyString(copper, true)
  end
  local gold = math.floor(copper / 10000)
  local silver = math.floor((copper % 10000) / 100)
  return string.format("%dg %02ds %02dc", gold, silver, copper % 100)
end

function ns.DataAgeHours()
  local data = AuctionWhoreData
  if type(data) ~= "table" or not data.generated or not GetServerTime then
    return nil
  end
  return (GetServerTime() - data.generated) / 3600
end

local function status()
  local house, houseID = ns.House()
  if not house then
    msg("no price data loaded. Run the auctionwhore collector, then /reload.")
    return
  end
  local count = 0
  for _ in pairs(house.items or {}) do
    count = count + 1
  end
  local age = ns.DataAgeHours()
  msg(string.format("house %d (%s): %d items, %d collector deals, data %s old.",
    houseID, house.name or "?", count, #(house.deals or {}),
    age and string.format("%.1fh", age) or "?"))
  msg(string.format("min confidence %.2f, margin %d%%, min profit %s, cut %d%%",
    ns.db.minConfidence, ns.db.margin * 100, ns.Money(ns.db.minProfit), ns.Cut() * 100))
end

local function listHouses()
  local data = AuctionWhoreData
  if type(data) ~= "table" or type(data.houses) ~= "table" then
    msg("no price data loaded.")
    return
  end
  for id, house in pairs(data.houses) do
    msg(string.format("%d: %s (cut %d%%)", id, house.name or "?", (house.cut or 0) * 100))
  end
end

SLASH_AUCTIONWHORE1 = "/aw"
SLASH_AUCTIONWHORE2 = "/auctionwhore"
SlashCmdList.AUCTIONWHORE = function(input)
  local command, arg = string.match(input or "", "^%s*(%S*)%s*(.-)%s*$")
  command = string.lower(command or "")
  if command == "house" then
    local id = tonumber(arg)
    if not id then
      listHouses()
      return
    end
    ns.db.house = id
    status()
  elseif command == "conf" and tonumber(arg) then
    ns.db.minConfidence = tonumber(arg)
    status()
  elseif command == "margin" and tonumber(arg) then
    ns.db.margin = tonumber(arg) / 100
    status()
  elseif command == "minprofit" and tonumber(arg) then
    ns.db.minProfit = math.floor(tonumber(arg))
    status()
  elseif command == "sniper" then
    if ns.ToggleSniper then
      ns.ToggleSniper()
    end
  elseif command == "" or command == "status" then
    status()
  else
    msg("/aw status | house [id] | conf <0-1> | margin <percent> | minprofit <copper> | sniper")
  end
end

local loader = CreateFrame("Frame")
loader:RegisterEvent("ADDON_LOADED")
loader:SetScript("OnEvent", function(self, event, name)
  if name ~= addonName then
    return
  end
  AuctionWhoreDB = AuctionWhoreDB or {}
  copyDefaults(AuctionWhoreDB, ns.defaults)
  ns.db = AuctionWhoreDB
  self:UnregisterEvent("ADDON_LOADED")

  local age = ns.DataAgeHours()
  if not ns.House() then
    msg("no price data yet. Run the auctionwhore collector, then /reload.")
  elseif age and age > 6 then
    msg(string.format("price data is %.0f hours old. Is the collector running?", age))
  end
end)
