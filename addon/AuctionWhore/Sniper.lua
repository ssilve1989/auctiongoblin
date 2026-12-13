-- Sniper: a window beside the auction house that finds listings below *market value*
-- (from the collector), not just below vendor price, and buys them one click at a time.
--
-- Flow: Scan (browse the whole AH, cheapest price per item) -> click a row (search that
-- item's listings) -> Buy (one click per auction; commodities need Buy then Confirm).
-- Every purchase is a separate hardware click, as Blizzard requires.
local _, ns = ...

local AH = C_AuctionHouse
local ROW_COUNT = 14
local ROW_HEIGHT = 20

local frame
local rows = {}
local entries = {}
local offset = 0
local state = {
  scanning = false,
  scanned = false,
  selected = nil,   -- entry being inspected
  action = nil,     -- what the Buy button will do next
}

-- Browse results sort by Price; an item's individual listings sort by Buyout (as the
-- Blizzard UI does), so the cheapest auctions arrive on the first page.
local function sorts(order)
  if Enum and Enum.AuctionHouseSortOrder and Enum.AuctionHouseSortOrder[order] then
    return { { sortOrder = Enum.AuctionHouseSortOrder[order], reverseSort = false } }
  end
  return {}
end

local function itemName(itemID)
  local name = C_Item and C_Item.GetItemNameByID and C_Item.GetItemNameByID(itemID)
  if not name and C_Item and C_Item.RequestLoadItemDataByID then
    C_Item.RequestLoadItemDataByID(itemID)
  end
  return name or ("item " .. itemID)
end

local function setStatus(text)
  if frame then
    frame.status:SetText(text or "")
  end
end

local function setAction(action)
  state.action = action
  if not frame then
    return
  end
  if action then
    frame.buy:SetText(action.label)
    frame.buy:Enable()
  else
    frame.buy:SetText("Buy")
    frame.buy:Disable()
  end
end

local function refreshRows()
  if not frame then
    return
  end
  for i = 1, ROW_COUNT do
    local row = rows[i]
    local entry = entries[i + offset]
    row.entry = entry
    if entry then
      row.name:SetText(itemName(entry.itemID))
      row.price:SetText(ns.Money(entry.price))
      row.profit:SetText(ns.Money(math.max(0, entry.profit)) .. (entry.reason == "vendor" and " v" or ""))
      if state.selected == entry then
        row.highlight:Show()
      else
        row.highlight:Hide()
      end
      row:Show()
    else
      row:Hide()
    end
  end
end

local function sortEntries()
  table.sort(entries, function(a, b)
    return a.profit > b.profit
  end)
end

-- Collector deals are up to an hour old but show something useful before the first scan.
local function seedFromCollector()
  wipe(entries)
  local house = ns.House()
  for _, deal in ipairs((house and house.deals) or {}) do
    local itemID, qty, maxUnit, _, profit = deal[1], deal[2], deal[3], deal[4], deal[5]
    entries[#entries + 1] = {
      itemID = itemID,
      itemKey = AH.MakeItemKey(itemID),
      price = maxUnit,
      quantity = qty,
      profit = math.floor(profit / math.max(1, qty)),
      reason = "collector",
    }
  end
  sortEntries()
  offset = 0
  refreshRows()
  setStatus(#entries > 0 and string.format("%d deals from collector data. Scan for live prices.", #entries)
    or "Scan to find deals.")
end

local function rebuildFromBrowse()
  wipe(entries)
  for _, result in ipairs(AH.GetBrowseResults() or {}) do
    local itemID = result.itemKey and result.itemKey.itemID
    local price = result.minPrice
    if itemID and price and price > 0 then
      local maxBuy, reason = ns.MaxBuyPrice(itemID)
      if maxBuy and price <= maxBuy then
        entries[#entries + 1] = {
          itemID = itemID,
          itemKey = result.itemKey,
          price = price,
          quantity = result.totalQuantity or 0,
          profit = ns.ProfitPerUnit(itemID, price),
          reason = reason,
        }
      end
    end
  end
  sortEntries()
  refreshRows()
end

local function continueScan()
  if not state.scanning then
    return
  end
  if AH.HasFullBrowseResults() then
    state.scanning = false
    state.scanned = true
    setStatus(string.format("Scan done: %d deals across %d items.", #entries, #(AH.GetBrowseResults() or {})))
    return
  end
  if AH.IsThrottledMessageSystemReady() then
    AH.RequestMoreBrowseResults()
  end
  setStatus(string.format("Scanning... %d items, %d deals", #(AH.GetBrowseResults() or {}), #entries))
end

local function startScan()
  if not ns.House() then
    ns.msg("no collector data loaded, so only vendor-price deals can be found.")
  end
  state.scanning = true
  state.selected = nil
  setAction(nil)
  offset = 0
  AH.SendBrowseQuery({
    searchString = "",
    sorts = sorts("Price"),
    filters = {},
    itemClassFilters = {},
  })
  setStatus("Scanning...")
end

local function inspect(entry)
  state.selected = entry
  setAction(nil)
  refreshRows()
  setStatus("Searching " .. itemName(entry.itemID) .. "...")
  AH.SendSearchQuery(entry.itemKey, sorts("Buyout"), true)
end

local function onItemResults(itemKey)
  local entry = state.selected
  if not entry or not itemKey or itemKey.itemID ~= entry.itemID then
    return
  end
  local maxBuy = ns.MaxBuyPrice(entry.itemID)
  local best
  for i = 1, AH.GetNumItemSearchResults(itemKey) do
    local info = AH.GetItemSearchResultInfo(itemKey, i)
    if info and info.buyoutAmount and not info.containsOwnerItem then
      local unit = math.floor(info.buyoutAmount / math.max(1, info.quantity or 1))
      if maxBuy and unit <= maxBuy and (not best or unit < best.unit) then
        best = { auctionID = info.auctionID, buyout = info.buyoutAmount, quantity = info.quantity or 1, unit = unit }
      end
    end
  end
  if not best then
    setStatus("Nothing under your max price any more.")
    return
  end
  setStatus(string.format("Cheapest: %d for %s (max %s each)", best.quantity, ns.Money(best.buyout), ns.Money(maxBuy)))
  setAction({
    label = "Buy " .. best.quantity .. " for " .. ns.Money(best.buyout),
    run = function()
      if GetMoney() < best.buyout then
        setStatus("Not enough gold.")
        return
      end
      AH.PlaceBid(best.auctionID, best.buyout)
      setAction(nil)
      setStatus("Buying...")
    end,
  })
end

local function onCommodityResults(itemID)
  local entry = state.selected
  if not entry or itemID ~= entry.itemID then
    return
  end
  local maxBuy = ns.MaxBuyPrice(itemID)
  local quantity, total = 0, 0
  for i = 1, AH.GetNumCommoditySearchResults(itemID) do
    local info = AH.GetCommoditySearchResultInfo(itemID, i)
    if not info or not maxBuy or info.unitPrice > maxBuy then
      break
    end
    if not info.containsOwnerItem then
      quantity = quantity + info.quantity
      total = total + info.quantity * info.unitPrice
    end
  end
  if quantity == 0 then
    setStatus("Nothing under your max price any more.")
    return
  end
  setStatus(string.format("%d available under %s each", quantity, ns.Money(maxBuy)))
  setAction({
    label = "Buy " .. quantity .. " (~" .. ns.Money(total) .. ")",
    run = function()
      if GetMoney() < total then
        setStatus("Not enough gold.")
        return
      end
      state.commodity = { itemID = itemID, quantity = quantity, maxBuy = maxBuy }
      AH.StartCommoditiesPurchase(itemID, quantity)
      setAction(nil)
      setStatus("Getting final price...")
    end,
  })
end

local function onCommodityPrice(unitPrice, totalPrice)
  local pending = state.commodity
  if not pending then
    return
  end
  if unitPrice > pending.maxBuy then
    AH.CancelCommoditiesPurchase()
    state.commodity = nil
    setStatus("Price moved to " .. ns.Money(unitPrice) .. " each; cancelled.")
    return
  end
  setAction({
    label = "Confirm " .. pending.quantity .. " for " .. ns.Money(totalPrice),
    run = function()
      AH.ConfirmCommoditiesPurchase(pending.itemID, pending.quantity)
      state.commodity = nil
      setAction(nil)
      setStatus("Buying...")
    end,
  })
end

local function onPurchaseDone(success)
  setStatus(success and "Bought. Checking for more..." or "Purchase failed.")
  if state.selected then
    AH.SendSearchQuery(state.selected.itemKey, sorts("Buyout"), true)
  end
end

local function createRow(parent, index)
  local row = CreateFrame("Button", nil, parent)
  row:SetSize(388, ROW_HEIGHT)
  row:SetPoint("TOPLEFT", parent, "TOPLEFT", 14, -52 - (index - 1) * ROW_HEIGHT)
  row.highlight = row:CreateTexture(nil, "BACKGROUND")
  row.highlight:SetAllPoints()
  row.highlight:SetColorTexture(1, 0.82, 0, 0.15)
  row.highlight:Hide()
  row:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight", "ADD")
  row.name = row:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
  row.name:SetPoint("LEFT", 2, 0)
  row.name:SetWidth(170)
  row.name:SetJustifyH("LEFT")
  row.price = row:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
  row.price:SetPoint("LEFT", 176, 0)
  row.price:SetWidth(100)
  row.price:SetJustifyH("RIGHT")
  row.profit = row:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
  row.profit:SetPoint("LEFT", 282, 0)
  row.profit:SetWidth(104)
  row.profit:SetJustifyH("RIGHT")
  row:SetScript("OnClick", function(self)
    if self.entry then
      inspect(self.entry)
    end
  end)
  return row
end

local function header(parent, text, x, width, justify)
  local fs = parent:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  fs:SetPoint("TOPLEFT", parent, "TOPLEFT", 16 + x, -36)
  fs:SetWidth(width)
  fs:SetJustifyH(justify)
  fs:SetText(text)
end

local function createFrame()
  local parent = AuctionHouseFrame or UIParent
  frame = CreateFrame("Frame", "AuctionWhoreSniperFrame", parent, "BasicFrameTemplateWithInset")
  frame:SetSize(416, 52 + ROW_COUNT * ROW_HEIGHT + 70)
  if parent == UIParent then
    frame:SetPoint("CENTER")
  else
    frame:SetPoint("TOPLEFT", parent, "TOPRIGHT", 4, 0)
  end
  frame:SetFrameStrata("HIGH")
  frame:EnableMouse(true)
  frame:EnableMouseWheel(true)

  local title = frame:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
  title:SetPoint("TOP", 0, -5)
  title:SetText("AuctionWhore Sniper")

  header(frame, "Item", 0, 170, "LEFT")
  header(frame, "Price", 176, 100, "RIGHT")
  header(frame, "Profit/unit", 282, 104, "RIGHT")

  for i = 1, ROW_COUNT do
    rows[i] = createRow(frame, i)
  end

  frame:SetScript("OnMouseWheel", function(_, delta)
    offset = math.max(0, math.min(offset - delta * 3, math.max(0, #entries - ROW_COUNT)))
    refreshRows()
  end)

  frame.status = frame:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  frame.status:SetPoint("BOTTOMLEFT", 16, 42)
  frame.status:SetPoint("BOTTOMRIGHT", -16, 42)
  frame.status:SetJustifyH("LEFT")

  local scan = CreateFrame("Button", nil, frame, "UIPanelButtonTemplate")
  scan:SetSize(100, 24)
  scan:SetPoint("BOTTOMLEFT", 14, 12)
  scan:SetText("Scan")
  scan:SetScript("OnClick", startScan)

  frame.buy = CreateFrame("Button", nil, frame, "UIPanelButtonTemplate")
  frame.buy:SetSize(270, 24)
  frame.buy:SetPoint("BOTTOMRIGHT", -14, 12)
  frame.buy:SetScript("OnClick", function()
    if state.action then
      state.action.run()
    end
  end)
  setAction(nil)
end

function ns.ToggleSniper()
  if not AH then
    ns.msg("this client has no C_AuctionHouse API.")
    return
  end
  if not frame then
    createFrame()
    seedFromCollector()
  end
  frame:SetShown(not frame:IsShown())
end

local events = CreateFrame("Frame")
events:RegisterEvent("AUCTION_HOUSE_SHOW")
events:RegisterEvent("AUCTION_HOUSE_CLOSED")
events:RegisterEvent("AUCTION_HOUSE_BROWSE_RESULTS_UPDATED")
events:RegisterEvent("AUCTION_HOUSE_BROWSE_RESULTS_ADDED")
events:RegisterEvent("AUCTION_HOUSE_THROTTLED_SYSTEM_READY")
events:RegisterEvent("ITEM_SEARCH_RESULTS_UPDATED")
events:RegisterEvent("COMMODITY_SEARCH_RESULTS_UPDATED")
events:RegisterEvent("COMMODITY_PRICE_UPDATED")
events:RegisterEvent("COMMODITY_PRICE_UNAVAILABLE")
events:RegisterEvent("COMMODITY_PURCHASE_SUCCEEDED")
events:RegisterEvent("COMMODITY_PURCHASE_FAILED")
events:RegisterEvent("AUCTION_HOUSE_PURCHASE_COMPLETED")
events:RegisterEvent("GET_ITEM_INFO_RECEIVED")

events:SetScript("OnEvent", function(_, event, ...)
  if event == "AUCTION_HOUSE_SHOW" then
    if not frame then
      createFrame()
    end
    seedFromCollector()
    frame:Show()
  elseif event == "AUCTION_HOUSE_CLOSED" then
    state.scanning = false
    state.selected = nil
    state.commodity = nil
    setAction(nil)
    if frame then
      frame:Hide()
    end
  elseif event == "AUCTION_HOUSE_BROWSE_RESULTS_UPDATED" or event == "AUCTION_HOUSE_BROWSE_RESULTS_ADDED" then
    if state.scanning then
      rebuildFromBrowse()
      continueScan()
    end
  elseif event == "AUCTION_HOUSE_THROTTLED_SYSTEM_READY" then
    continueScan()
  elseif event == "ITEM_SEARCH_RESULTS_UPDATED" then
    onItemResults(...)
  elseif event == "COMMODITY_SEARCH_RESULTS_UPDATED" then
    onCommodityResults(...)
  elseif event == "COMMODITY_PRICE_UPDATED" then
    onCommodityPrice(...)
  elseif event == "COMMODITY_PRICE_UNAVAILABLE" then
    state.commodity = nil
    setStatus("Price unavailable; try again.")
  elseif event == "COMMODITY_PURCHASE_SUCCEEDED" or event == "AUCTION_HOUSE_PURCHASE_COMPLETED" then
    onPurchaseDone(true)
  elseif event == "COMMODITY_PURCHASE_FAILED" then
    onPurchaseDone(false)
  elseif event == "GET_ITEM_INFO_RECEIVED" then
    if frame and frame:IsShown() then
      refreshRows()
    end
  end
end)
