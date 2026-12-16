-- Market window: the collector's trend signals, and advice for what you own.
--
--  Signals tab   items the collector rates BUY / SELL / HOLD, with normal price, trend and
--                target prices. Click a BUY row at the auction house to load it in the sniper.
--  My items tab  what's in your bags and on the auction house, with a verdict for each:
--                sell now, hold, relist, or cancel. Auction data refreshes while the AH is open.
--  Both tabs sort by any column: click its header (again to reverse, a third time for default).
local _, ns = ...

local ROW_COUNT = 18
local ROW_HEIGHT = 20
local WIDTH = 720
local LIST_TOP = 78

local frame
local rows = {}
local entries = {}
local offset = 0
local tab = "signals"
local actionFilter = "BUY"
local owned = {}         -- itemID -> { count = n in bags }
local auctions = {}      -- itemID -> { count = units listed, unit = your lowest unit price }
local auctionsKnown = false -- only true while the AH is open and owned auctions were read
local auctionsUnresolved = false -- some auction's item data wasn't cached yet

local function itemName(itemID)
  local name = C_Item and C_Item.GetItemNameByID and C_Item.GetItemNameByID(itemID)
  if not name and C_Item and C_Item.RequestLoadItemDataByID then
    C_Item.RequestLoadItemDataByID(itemID)
  end
  return name or ("item " .. itemID)
end

local function itemIcon(itemID)
  if C_Item and C_Item.GetItemIconByID then
    return C_Item.GetItemIconByID(itemID)
  end
  return GetItemIcon and GetItemIcon(itemID)
end

local function percent(value)
  local color = value > 0.5 and "|cff3fbf7f" or (value < -0.5 and "|cffe0655a" or "|cffffffff")
  return string.format("%s%+.0f%%|r", color, value)
end

-- Columns. `value` gives the sort key for an entry (nil sorts last); `text` columns sort A-Z
-- first, numbers biggest first.
local ACTION_ORDER = { BUY = 1, SELL = 2, HOLD = 3 }
local function sortName(e)
  return string.lower(itemName(e.itemID))
end
local function sortAction(e)
  return e.signal and ACTION_ORDER[e.signal.action]
end

local SIGNAL_COLUMNS = {
  { key = "name", title = "Item", x = 28, width = 190, justify = "LEFT", text = true, value = sortName },
  { key = "action", title = "Signal", x = 222, width = 50, justify = "LEFT", text = true, value = sortAction },
  { key = "now", title = "Cheapest", x = 276, width = 86, justify = "RIGHT",
    value = function(e) return e.signal.minBuyout end },
  { key = "fair", title = "Normal", x = 366, width = 86, justify = "RIGHT",
    value = function(e) return e.signal.fair end },
  { key = "vs", title = "vs normal", x = 456, width = 64, justify = "RIGHT",
    value = function(e) return e.vs end },
  { key = "trend", title = "Trend/day", x = 524, width = 60, justify = "RIGHT",
    value = function(e) return e.signal.trendPctDay end },
  { key = "target", title = "Target", x = 588, width = 96, justify = "RIGHT",
    value = function(e) return e.target end },
}
local MINE_COLUMNS = {
  { key = "name", title = "Item", x = 28, width = 170, justify = "LEFT", text = true, value = sortName },
  { key = "action", title = "Signal", x = 202, width = 46, justify = "LEFT", text = true, value = sortAction },
  { key = "held", title = "Have", x = 252, width = 52, justify = "RIGHT",
    value = function(e) return e.held + e.listed end },
  { key = "price", title = "Price", x = 308, width = 86, justify = "RIGHT",
    value = function(e) return e.price end },
  { key = "verdict", title = "What to do", x = 402, width = 280, justify = "LEFT", text = true,
    value = function(e) return e.verdict end },
}

-- Per tab: { key = column key, desc = bool }, or nil for the default ranking.
local function sortState()
  ns.db.marketSort = ns.db.marketSort or {}
  return ns.db.marketSort
end

local function findColumn(list, key)
  for _, column in ipairs(list) do
    if column.key == key then
      return column
    end
  end
end

-- Sorts entries by the tab's chosen column; returns false when the default ranking applies.
local function sortByColumn(list)
  local state = sortState()[tab]
  local column = state and findColumn(list, state.key)
  if not column then
    return false
  end
  local keys = {}
  for _, e in ipairs(entries) do
    keys[e] = column.value(e)
  end
  local desc = state.desc
  table.sort(entries, function(a, b)
    local x, y = keys[a], keys[b]
    if x == nil or y == nil or x == y then
      if (x == nil) ~= (y == nil) then
        return y == nil -- missing values last, whichever direction
      end
      return a.itemID < b.itemID
    end
    if desc then
      return x > y
    end
    return x < y
  end)
  return true
end

-- Data gathering ---------------------------------------------------------------------------

local function bagItems()
  wipe(owned)
  local container = C_Container
  local lastBag = NUM_BAG_SLOTS or 4
  for bag = 0, lastBag do
    local slots = (container and container.GetContainerNumSlots and container.GetContainerNumSlots(bag))
      or (GetContainerNumSlots and GetContainerNumSlots(bag)) or 0
    for slot = 1, slots do
      local itemID, count, bound
      if container and container.GetContainerItemInfo then
        local info = container.GetContainerItemInfo(bag, slot)
        if info then
          itemID, count, bound = info.itemID, info.stackCount, info.isBound
        end
      elseif GetContainerItemInfo then
        local _, legacyCount, _, _, _, _, _, _, _, legacyID = GetContainerItemInfo(bag, slot)
        itemID, count = legacyID, legacyCount
      end
      if itemID and not bound then
        local entry = owned[itemID] or { count = 0 }
        entry.count = entry.count + (count or 1)
        owned[itemID] = entry
      end
    end
  end
end

local function readOwnedAuctions()
  local AH = C_AuctionHouse
  if not AH or not AH.GetNumOwnedAuctions then
    return
  end
  wipe(auctions)
  auctionsKnown = true
  auctionsUnresolved = false
  for i = 1, AH.GetNumOwnedAuctions() do
    local info = AH.GetOwnedAuctionInfo(i)
    -- status 0 = active; sold auctions waiting in the mailbox are skipped.
    if info and info.itemKey and (info.status == nil or info.status == 0) and info.buyoutAmount then
      local itemID = info.itemKey.itemID
      local quantity = math.max(1, info.quantity or 1)
      -- Commodity auctions report a unit price, item auctions the whole stack's buyout.
      -- GetItemCommodityStatus only takes a bag ItemLocation, so ask the item key instead.
      -- Its info is nil until cached (ITEM_KEY_ITEM_INFO_RECEIVED follows): guessing would
      -- divide a unit price by the quantity again, so skip it and re-read once it arrives.
      local keyInfo = AH.GetItemKeyInfo and AH.GetItemKeyInfo(info.itemKey)
      if not keyInfo or keyInfo.isCommodity == nil then
        auctionsUnresolved = true
      else
        local isCommodity = keyInfo.isCommodity
        local unit = isCommodity and info.buyoutAmount or math.floor(info.buyoutAmount / quantity)
        local entry = auctions[itemID] or { count = 0 }
        entry.count = entry.count + quantity
        if not entry.unit or unit < entry.unit then
          entry.unit = unit
        end
        auctions[itemID] = entry
      end
    end
  end
end

local function buildSignals()
  wipe(entries)
  local house = ns.House()
  for itemID in pairs((house and house.items) or {}) do
    local s = ns.Signal(itemID)
    if s and (actionFilter == "ALL" or s.action == actionFilter) then
      entries[#entries + 1] = {
        itemID = itemID,
        signal = s,
        vs = ns.PercentVsNormal(s),
        target = (s.action == "BUY" and s.buyBelow) or s.sellAt,
        -- strongest first: biggest gap to normal, weighted by how fast it sells
        score = math.abs(s.z) * math.min(s.soldPerDay + 1, 50),
      }
    end
  end
  if not sortByColumn(SIGNAL_COLUMNS) then
    table.sort(entries, function(a, b)
      return a.score > b.score
    end)
  end
end

local function buildMine()
  wipe(entries)
  bagItems()
  local ids = {}
  for itemID in pairs(owned) do
    ids[itemID] = true
  end
  for itemID in pairs(auctions) do
    ids[itemID] = true
  end
  for itemID in pairs(ids) do
    if ns.Row(itemID) then
      local listing = auctions[itemID]
      local verdict, price = ns.Recommend(itemID, listing and listing.unit, listing and listing.count)
      local cost = ns.AverageCost(itemID)
      if cost and price then
        local profit = math.floor(price * (1 - ns.Cut())) - cost
        verdict = verdict .. string.format(" |cffaaaaaa(paid %s, %s each)|r", ns.Money(cost),
          (profit >= 0 and "+" or "") .. ns.Money(profit))
      end
      entries[#entries + 1] = {
        itemID = itemID,
        signal = ns.Signal(itemID),
        held = (owned[itemID] and owned[itemID].count or 0),
        listed = listing and listing.count or 0,
        price = price,
        verdict = verdict,
        urgent = string.find(verdict, "^Sell now") or string.find(verdict, "^Undercut")
          or string.find(verdict, "^Cancel") or string.find(verdict, "^Underpriced"),
      }
    end
  end
  if not sortByColumn(MINE_COLUMNS) then
    table.sort(entries, function(a, b)
      if (a.urgent and true or false) ~= (b.urgent and true or false) then
        return a.urgent and true or false
      end
      return (a.price or 0) * (a.held + a.listed) > (b.price or 0) * (b.held + b.listed)
    end)
  end
end

-- Rendering ----------------------------------------------------------------------------------

local function columns()
  return tab == "signals" and SIGNAL_COLUMNS or MINE_COLUMNS
end

local function layoutRows()
  for _, row in ipairs(rows) do
    for _, cell in pairs(row.cells) do
      cell:Hide()
    end
    for _, column in ipairs(columns()) do
      local cell = row.cells[column.key]
      if not cell then
        cell = row:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
        cell:SetWordWrap(false)
        row.cells[column.key] = cell
      end
      cell:ClearAllPoints()
      cell:SetPoint("LEFT", column.x, 0)
      cell:SetWidth(column.width)
      cell:SetJustifyH(column.justify)
      cell:Show()
    end
  end
  local state = sortState()[tab]
  for i, header in ipairs(frame.headers) do
    local column = columns()[i]
    header.column = column
    if column then
      header:ClearAllPoints()
      header:SetPoint("TOPLEFT", frame, "TOPLEFT", 12 + column.x, -LIST_TOP + 20)
      header:SetWidth(column.width)
      header.label:SetJustifyH(column.justify)
      local title = column.title
      if state and state.key == column.key then
        local arrow = state.desc and "|TInterface\\Buttons\\Arrow-Down-Up:12:12|t"
          or "|TInterface\\Buttons\\Arrow-Up-Up:12:12|t"
        -- arrow on the inside edge, so right-aligned titles stay lined up with their numbers
        title = column.justify == "RIGHT" and (arrow .. "|cffffffff" .. title .. "|r")
          or ("|cffffffff" .. title .. "|r" .. arrow)
      end
      header.label:SetText(title)
      header:Show()
    else
      header:Hide()
    end
  end
end

local function render()
  if not frame or not frame:IsShown() then
    return
  end
  offset = math.max(0, math.min(offset, #entries - ROW_COUNT))
  for i = 1, ROW_COUNT do
    local row = rows[i]
    local entry = entries[i + offset]
    row.entry = entry
    if entry then
      local c = row.cells
      row.icon:SetTexture(itemIcon(entry.itemID))
      c.name:SetText(itemName(entry.itemID))
      local s = entry.signal
      c.action:SetText(s and ns.ColoredAction(s.action) or "")
      if tab == "signals" then
        c.now:SetText(ns.Money(s.minBuyout))
        c.fair:SetText(ns.Money(s.fair))
        c.vs:SetText(percent(entry.vs))
        c.trend:SetText(percent(s.trendPctDay))
        c.target:SetText((s.action == "BUY" and "< " or "") .. ns.Money(entry.target))
      else
        c.held:SetText(entry.held + entry.listed)
        c.price:SetText(ns.Money(entry.price))
        c.verdict:SetText(entry.verdict)
      end
      row:Show()
    else
      row:Hide()
    end
  end
  local house, houseID = ns.House()
  local summary = ""
  if house then
    summary = string.format("%s (%d): %.1f days of history", house.name or "?", houseID, house.historyDays or 0)
    local bt = house.backtest
    if bt and bt.signals >= 10 then
      summary = summary .. string.format(", BUY backtest %.0f%% profitable (median %+.0f%%)", bt.hitRate * 100, bt.medianReturn)
    else
      summary = summary .. ", BUY signals not yet validated"
    end
    local age = ns.DataAgeHours()
    if age then
      local text = string.format(" | prices %.0fh old", age)
      summary = summary .. (age > ns.STALE_HOURS and ("|cffe0655a" .. text .. " (run the collector, then /reload)|r") or text)
    end
  else
    summary = "No collector data loaded."
  end
  if tab == "mine" and not auctionsKnown then
    summary = summary .. " | open the auction house to include your auctions"
  end
  frame.summary:SetText(summary)
  frame.count:SetText(#entries > 0 and string.format("%d-%d of %d", offset + 1, math.min(offset + ROW_COUNT, #entries), #entries) or "nothing to show")
end

local function refresh()
  if not frame then
    return
  end
  if tab == "signals" then
    buildSignals()
  else
    buildMine()
  end
  offset = 0
  layoutRows()
  render()
  for name, button in pairs(frame.tabs) do
    button:SetEnabled(name ~= tab)
  end
  for _, button in ipairs(frame.filters) do
    button:SetShown(tab == "signals")
    button:SetEnabled(button.action ~= actionFilter)
  end
end

-- Construction ------------------------------------------------------------------------------

local function createRow(index)
  local row = CreateFrame("Button", nil, frame)
  row:SetSize(WIDTH - 24, ROW_HEIGHT)
  row:SetPoint("TOPLEFT", frame, "TOPLEFT", 12, -LIST_TOP - (index - 1) * ROW_HEIGHT)
  if index % 2 == 0 then
    local stripe = row:CreateTexture(nil, "BACKGROUND")
    stripe:SetAllPoints()
    stripe:SetColorTexture(1, 1, 1, 0.03)
  end
  row:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight", "ADD")
  row.icon = row:CreateTexture(nil, "ARTWORK")
  row.icon:SetSize(ROW_HEIGHT - 4, ROW_HEIGHT - 4)
  row.icon:SetPoint("LEFT", 4, 0)
  row.cells = {}
  row:SetScript("OnEnter", function(self)
    if not self.entry then
      return
    end
    GameTooltip:SetOwner(self, "ANCHOR_RIGHT")
    if GameTooltip.SetItemByID then
      GameTooltip:SetItemByID(self.entry.itemID)
    else
      GameTooltip:SetHyperlink("item:" .. self.entry.itemID)
    end
    GameTooltip:Show()
  end)
  row:SetScript("OnLeave", function()
    GameTooltip:Hide()
  end)
  row:SetScript("OnClick", function(self)
    if self.entry and ns.SniperInspect then
      ns.SniperInspect(self.entry.itemID)
    end
  end)
  return row
end

local function button(text, width, onClick)
  local b = CreateFrame("Button", nil, frame, "UIPanelButtonTemplate")
  b:SetSize(width, 22)
  b:SetText(text)
  b:SetScript("OnClick", onClick)
  return b
end

local function createFrame()
  frame = CreateFrame("Frame", "AuctionGoblinMarketFrame", UIParent, "BasicFrameTemplateWithInset")
  frame:SetSize(WIDTH, LIST_TOP + ROW_COUNT * ROW_HEIGHT + 40)
  local position = ns.db.marketPosition
  if position then
    frame:SetPoint(position[1], UIParent, position[2], position[3], position[4])
  else
    frame:SetPoint("CENTER")
  end
  frame:SetFrameStrata("HIGH")
  frame:SetClampedToScreen(true)
  frame:SetMovable(true)
  frame:EnableMouse(true)
  frame:EnableMouseWheel(true)
  frame:RegisterForDrag("LeftButton")
  frame:SetScript("OnDragStart", frame.StartMoving)
  frame:SetScript("OnDragStop", function(self)
    self:StopMovingOrSizing()
    local point, _, relativePoint, x, y = self:GetPoint(1)
    ns.db.marketPosition = { point, relativePoint, x, y }
  end)
  frame:SetScript("OnMouseWheel", function(_, delta)
    offset = math.max(0, math.min(offset - delta * 4, math.max(0, #entries - ROW_COUNT)))
    render()
  end)
  if UISpecialFrames then
    table.insert(UISpecialFrames, "AuctionGoblinMarketFrame") -- Escape closes it
  end

  local title = frame:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
  title:SetPoint("TOP", 0, -5)
  title:SetText("AuctionGoblin Market")

  frame.tabs = {
    signals = button("Signals", 90, function()
      tab = "signals"
      refresh()
    end),
    mine = button("My items", 90, function()
      tab = "mine"
      if AuctionHouseFrame and AuctionHouseFrame:IsShown() and C_AuctionHouse and C_AuctionHouse.QueryOwnedAuctions then
        C_AuctionHouse.QueryOwnedAuctions({})
      end
      refresh()
    end),
  }
  frame.tabs.signals:SetPoint("TOPLEFT", 12, -28)
  frame.tabs.mine:SetPoint("LEFT", frame.tabs.signals, "RIGHT", 4, 0)

  frame.filters = {}
  local previous = frame.tabs.mine
  for _, action in ipairs({ "BUY", "SELL", "HOLD", "ALL" }) do
    local b = button(action == "ALL" and "All" or ns.ColoredAction(action), 60, function()
      actionFilter = action
      refresh()
    end)
    b.action = action
    b:SetPoint("LEFT", previous, "RIGHT", previous == frame.tabs.mine and 24 or 2, 0)
    previous = b
    frame.filters[#frame.filters + 1] = b
  end

  -- Click a header to sort by it; click again to reverse, a third time for the default ranking.
  frame.headers = {}
  for i = 1, math.max(#SIGNAL_COLUMNS, #MINE_COLUMNS) do
    local header = CreateFrame("Button", nil, frame)
    header:SetHeight(16)
    header.label = header:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
    header.label:SetAllPoints()
    header.label:SetWordWrap(false)
    header:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight", "ADD")
    header:SetScript("OnClick", function(self)
      local column = self.column
      if not column then
        return
      end
      local sorts = sortState()
      local current = sorts[tab]
      local firstDesc = not column.text
      if not current or current.key ~= column.key then
        sorts[tab] = { key = column.key, desc = firstDesc }
      elseif current.desc == firstDesc then
        current.desc = not firstDesc
      else
        sorts[tab] = nil
      end
      refresh()
    end)
    header:SetScript("OnEnter", function(self)
      GameTooltip:SetOwner(self, "ANCHOR_TOP")
      GameTooltip:SetText("Click to sort; again to reverse; a third time for the default order.", 1, 1, 1, 1, true)
      GameTooltip:Show()
    end)
    header:SetScript("OnLeave", function()
      GameTooltip:Hide()
    end)
    frame.headers[i] = header
  end
  for i = 1, ROW_COUNT do
    rows[i] = createRow(i)
  end

  frame.summary = frame:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
  frame.summary:SetPoint("BOTTOMLEFT", 16, 14)
  frame.count = frame:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
  frame.count:SetPoint("BOTTOMRIGHT", -16, 14)
end

function ns.ToggleMarket()
  if frame and frame:IsShown() then
    frame:Hide()
    return
  end
  if not frame then
    createFrame()
  end
  frame:Show()
  refresh()
end

local events = CreateFrame("Frame")
events:RegisterEvent("OWNED_AUCTIONS_UPDATED")
events:RegisterEvent("AUCTION_HOUSE_SHOW")
events:RegisterEvent("AUCTION_HOUSE_CLOSED")
events:RegisterEvent("BAG_UPDATE_DELAYED")
events:RegisterEvent("GET_ITEM_INFO_RECEIVED")
events:RegisterEvent("ITEM_KEY_ITEM_INFO_RECEIVED")
events:SetScript("OnEvent", function(_, event)
  if event == "AUCTION_HOUSE_SHOW" then
    if C_AuctionHouse and C_AuctionHouse.QueryOwnedAuctions then
      C_AuctionHouse.QueryOwnedAuctions({})
    end
  elseif event == "AUCTION_HOUSE_CLOSED" then
    -- Auctions sell and expire while you're away; don't advise on a stale list.
    wipe(auctions)
    auctionsKnown = false
    if frame and frame:IsShown() and tab == "mine" then
      refresh()
    end
  elseif event == "OWNED_AUCTIONS_UPDATED" then
    readOwnedAuctions()
    if frame and frame:IsShown() and tab == "mine" then
      refresh()
    end
  elseif event == "GET_ITEM_INFO_RECEIVED" or event == "ITEM_KEY_ITEM_INFO_RECEIVED" then
    if auctionsUnresolved and auctionsKnown then
      readOwnedAuctions()
      if frame and frame:IsShown() and tab == "mine" then
        refresh()
      end
    end
    -- names arrive in bursts; one redraw covers them
    if frame and frame:IsShown() and not frame.namePending and C_Timer then
      frame.namePending = true
      C_Timer.After(0.3, function()
        frame.namePending = nil
        render()
      end)
    end
  elseif event == "BAG_UPDATE_DELAYED" then
    if frame and frame:IsShown() and tab == "mine" then
      refresh()
    end
  end
end)
