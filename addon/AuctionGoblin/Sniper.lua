-- Sniper: a window beside the auction house that finds listings below resale value
-- (collector market value after the AH cut, or vendor price) and buys them one click
-- at a time.
--
-- Flow: Scan (browse the whole AH: cheapest price per item) -> click a row (load that
-- item's listings) -> Buy (one click per auction; commodities need Buy then Confirm).
-- Every purchase is a separate hardware click, as Blizzard requires.
--
-- Performance: scan results are evaluated incrementally under a per-frame time budget,
-- never force item data to load, redraw at most a few times a second, and page requests
-- are spaced out. Earlier versions re-evaluated everything on every page and lagged.
local _, ns = ...

local AH = C_AuctionHouse

local ROW_COUNT = 16
local ROW_HEIGHT = 22
local FRAME_WIDTH = 660
local LIST_TOP = 80
local FRAME_BUDGET_MS = 4
local FALLBACK_PER_FRAME = 150
local PAGE_DELAY_S = 0.5
local PAGE_TIMEOUT_S = 10
local REDRAW_DELAY_S = 0.25

local COLUMNS = {
  { key = "name", title = "Item", x = 28, width = 206, justify = "LEFT" },
  { key = "quantity", title = "Qty", x = 238, width = 44, justify = "RIGHT" },
  { key = "price", title = "Price", x = 286, width = 86, justify = "RIGHT" },
  { key = "resale", title = "Resale", x = 376, width = 86, justify = "RIGHT" },
  { key = "each", title = "Profit each", x = 466, width = 80, justify = "RIGHT" },
  { key = "upTo", title = "Up to", x = 550, width = 80, justify = "RIGHT" },
}

local frame
local rows = {}
local entries = {}
local offset = 0
local sortKey = "upTo"
local selected        -- entry whose listings are loaded
local pendingItemPurchase       -- { itemID, quantity, cost } awaiting confirmation
local pendingCommodityPurchase
local action          -- what the Buy button does next
local pendingCommodity

local scan = {
  active = false,
  processed = 0,      -- browse results already queued
  queue = {},
  head = 1,
  waitingForPage = false,
  lastRequest = 0,
}
local view = { dirty = false, lastRedraw = 0 }

local driver = CreateFrame("Frame")
driver:Hide()

local function wake()
  driver:Show()
end

local function markDirty()
  view.dirty = true
  wake()
end

-- Sorting -----------------------------------------------------------------------------

local function sorts(order)
  if Enum and Enum.AuctionHouseSortOrder and Enum.AuctionHouseSortOrder[order] then
    return { { sortOrder = Enum.AuctionHouseSortOrder[order], reverseSort = false } }
  end
  return {}
end

local function compareEntries(a, b)
  if sortKey == "price" then
    return a.price < b.price
  end
  local av, bv = a[sortKey] or 0, b[sortKey] or 0
  if av == bv then
    return a.upTo > b.upTo
  end
  return av > bv
end

-- Item display helpers (only ever called for visible rows) -----------------------------

local function itemName(itemID)
  local name = C_Item and C_Item.GetItemNameByID and C_Item.GetItemNameByID(itemID)
  if not name and C_Item and C_Item.RequestLoadItemDataByID then
    C_Item.RequestLoadItemDataByID(itemID)
  end
  return name or ("item " .. itemID)
end

local function coloredName(itemID)
  local name = itemName(itemID)
  local quality = C_Item and C_Item.GetItemQualityByID and C_Item.GetItemQualityByID(itemID)
  local color = quality and ITEM_QUALITY_COLORS and ITEM_QUALITY_COLORS[quality]
  if color and color.hex then
    return color.hex .. name .. "|r"
  end
  return name
end

local function itemIcon(itemID)
  if C_Item and C_Item.GetItemIconByID then
    return C_Item.GetItemIconByID(itemID)
  end
  return GetItemIcon and GetItemIcon(itemID)
end

-- Deal evaluation -----------------------------------------------------------------------

-- Returns an entry if buying at `price` clears the margin and the per-purchase profit
-- minimum, else nil. `quantity` is the most that could be at this price, so `upTo` is a
-- ceiling; the real figure comes from the item's listings once the row is clicked.
local function evaluate(itemID, itemKey, price, quantity, source)
  local resale, maxBuy, reason = ns.Evaluate(itemID, true)
  if not maxBuy or price > maxBuy then
    return nil
  end
  local each = resale - price
  local upTo = each * math.max(1, quantity)
  if each <= 0 or upTo < ns.db.minProfit then
    return nil
  end
  return {
    itemID = itemID,
    itemKey = itemKey,
    price = price,
    quantity = quantity,
    resale = resale,
    maxBuy = maxBuy,
    each = each,
    upTo = upTo,
    reason = reason,
    source = source,
  }
end

-- Rendering -------------------------------------------------------------------------------

local function setStatus(text)
  if frame then
    frame.status:SetText(text or "")
  end
end

local function setAction(newAction)
  action = newAction
  if not frame then
    return
  end
  if newAction then
    frame.buy:SetText(newAction.label)
    frame.buy:Enable()
  else
    frame.buy:SetText("Buy")
    frame.buy:Disable()
  end
end

local function setDetail(entry)
  if not frame then
    return
  end
  if not entry then
    frame.detail:SetText("Click a row to load its listings.")
    return
  end
  local row = ns.Row(entry.itemID)
  local market = row and string.format("market %s, %d%% conf, %.1f sold/day", ns.Money(row[1]), row[5] * 100, row[4])
    or "no market data"
  local vendor = ns.VendorPrice(entry.itemID, true)
  frame.detail:SetText(string.format("%s  |cffaaaaaa%s%s|r\nBuy up to %s each (resale %s via %s)",
    coloredName(entry.itemID), market, vendor and (", vendor " .. ns.Money(vendor)) or "",
    ns.Money(entry.maxBuy), ns.Money(entry.resale), entry.reason or "?"))
end

local function redraw()
  view.dirty = false
  view.lastRedraw = GetTime()
  if not frame or not frame:IsShown() then
    return
  end
  table.sort(entries, compareEntries)
  offset = math.max(0, math.min(offset, #entries - ROW_COUNT))
  for i = 1, ROW_COUNT do
    local row = rows[i]
    local entry = entries[i + offset]
    row.entry = entry
    if entry then
      row.icon:SetTexture(itemIcon(entry.itemID))
      row.cells.name:SetText(coloredName(entry.itemID) .. (entry.source == "collector" and " |cff888888(1h)|r" or ""))
      row.cells.quantity:SetText(entry.quantity)
      row.cells.price:SetText(ns.Money(entry.price))
      row.cells.resale:SetText(ns.Money(entry.resale) .. (entry.reason == "vendor" and " |cffaaaaaav|r" or ""))
      row.cells.each:SetText(ns.Money(entry.each))
      row.cells.upTo:SetText(ns.Money(entry.upTo))
      row.selected:SetShown(selected ~= nil and selected.itemID == entry.itemID)
      row:Show()
    else
      row:Hide()
    end
  end
  if #entries == 0 then
    frame.range:SetText("")
  else
    frame.range:SetText(string.format("%d-%d of %d", offset + 1, math.min(offset + ROW_COUNT, #entries), #entries))
  end
end

local function isVisible(itemID)
  for i = 1, ROW_COUNT do
    local entry = rows[i] and rows[i].entry
    if entry and entry.itemID == itemID then
      return true
    end
  end
  return false
end

-- Scanning -------------------------------------------------------------------------------

local function queueNewBrowseResults()
  local results = AH.GetBrowseResults() or {}
  if #results < scan.processed then
    scan.processed = 0 -- a different search replaced the results
  end
  for i = scan.processed + 1, #results do
    scan.queue[#scan.queue + 1] = results[i]
  end
  scan.processed = #results
  scan.waitingForPage = false
  wake()
end

local function processQueue()
  local queue = scan.queue
  local timed = debugprofilestop ~= nil
  local started = timed and debugprofilestop() or 0
  local done = 0
  while scan.head <= #queue do
    local result = queue[scan.head]
    scan.head = scan.head + 1
    local itemID = result.itemKey and result.itemKey.itemID
    if itemID and result.minPrice and result.minPrice > 0 then
      local entry = evaluate(itemID, result.itemKey, result.minPrice, result.totalQuantity or 1, "live")
      if entry then
        entries[#entries + 1] = entry
        view.dirty = true
      end
    end
    done = done + 1
    if (timed and debugprofilestop() - started > FRAME_BUDGET_MS) or (not timed and done >= FALLBACK_PER_FRAME) then
      return
    end
  end
  wipe(queue)
  scan.head = 1
end

local function stopScan(text)
  scan.active = false
  scan.waitingForPage = false
  wipe(scan.queue)
  scan.head = 1
  if frame then
    frame.scan:SetText("Scan")
  end
  setStatus(text)
  markDirty()
end

local function startScan()
  if not ns.House() then
    ns.msg("no collector data loaded, so only vendor-price deals can be found.")
  end
  wipe(entries)
  wipe(scan.queue)
  scan.head = 1
  scan.processed = 0
  scan.active = true
  scan.waitingForPage = true
  scan.lastRequest = GetTime()
  selected = nil
  setAction(nil)
  setDetail(nil)
  offset = 0
  frame.scan:SetText("Stop")
  AH.SendBrowseQuery({
    searchString = "",
    sorts = sorts("Price"),
    filters = {},
    itemClassFilters = {},
  })
  setStatus("Scanning...")
  markDirty()
end

driver:SetScript("OnUpdate", function(self)
  local now = GetTime()
  local pending = scan.head <= #scan.queue
  if pending then
    processQueue()
    pending = scan.head <= #scan.queue
  end

  if scan.active and not pending then
    if scan.waitingForPage and now - scan.lastRequest > PAGE_TIMEOUT_S then
      scan.waitingForPage = false
    end
    if not scan.waitingForPage then
      if AH.HasFullBrowseResults() then
        stopScan(string.format("Scan done: %d items checked, %d deals.", scan.processed, #entries))
      elseif now - scan.lastRequest >= PAGE_DELAY_S and AH.IsThrottledMessageSystemReady() then
        scan.waitingForPage = true
        scan.lastRequest = now
        AH.RequestMoreBrowseResults()
      end
    end
  end

  if view.dirty and now - view.lastRedraw >= REDRAW_DELAY_S then
    if scan.active then
      setStatus(string.format("Scanning... %d items checked, %d deals", scan.processed, #entries))
    end
    redraw()
  end

  if not scan.active and not pending and not view.dirty then
    self:Hide()
  end
end)

-- Collector deals are up to an hour old but give something to look at before a scan.
local function seedFromCollector()
  wipe(entries)
  local house = ns.House()
  for _, deal in ipairs((house and house.deals) or {}) do
    local itemID, quantity, maxUnit = deal[1], deal[2], deal[3]
    local entry = evaluate(itemID, AH.MakeItemKey(itemID), maxUnit, quantity, "collector")
    if entry then
      entries[#entries + 1] = entry
    end
  end
  offset = 0
  setStatus(#entries > 0 and string.format("%d deals from collector data (up to 1h old). Scan for live prices.", #entries)
    or "Click Scan to find deals.")
  markDirty()
end

-- Re-filter after a settings change, without a new scan.
function ns.OnSettingsChanged()
  if not frame then
    return
  end
  frame.refreshSettings()
  if scan.processed > 0 and AuctionHouseFrame and AuctionHouseFrame:IsShown() then
    wipe(entries)
    wipe(scan.queue)
    scan.head = 1
    scan.processed = 0
    queueNewBrowseResults()
  else
    seedFromCollector()
  end
end

-- Buying ---------------------------------------------------------------------------------

local function inspect(entry)
  selected = entry
  pendingCommodity = nil
  setAction(nil)
  setDetail(entry)
  setStatus("Loading listings...")
  markDirty()
  AH.SendSearchQuery(entry.itemKey, sorts("Buyout"), true)
end

local function belowMinimum(profit)
  setStatus(string.format("Best buy makes %s, under your %s minimum.", ns.Money(profit), ns.Money(ns.db.minProfit)))
end

-- Price limits for the selected entry. Rows opened from the Market window keep the trend
-- signal's limits; scan results are re-evaluated with fresh item data.
local function limitsFor(entry)
  if entry.source == "market" and entry.maxBuy and entry.maxBuy > 0 then
    return entry.resale, entry.maxBuy
  end
  return ns.Evaluate(entry.itemID, false)
end

local function onItemResults(itemKey)
  local entry = selected
  if not entry or not itemKey or itemKey.itemID ~= entry.itemID then
    return
  end
  local resale, maxBuy = limitsFor(entry)
  if not maxBuy then
    setStatus("No resale value for this item any more.")
    return
  end
  local best
  for i = 1, AH.GetNumItemSearchResults(itemKey) do
    local info = AH.GetItemSearchResultInfo(itemKey, i)
    if info and info.buyoutAmount and not info.containsOwnerItem then
      local quantity = math.max(1, info.quantity or 1)
      local unit = math.floor(info.buyoutAmount / quantity)
      if unit <= maxBuy then
        local profit = (resale - unit) * quantity
        if not best or profit > best.profit then
          best = { auctionID = info.auctionID, buyout = info.buyoutAmount, quantity = quantity, profit = profit }
        end
      end
    end
  end
  if not best then
    setStatus("Nothing under your max price any more.")
    return
  end
  if best.profit < ns.db.minProfit then
    belowMinimum(best.profit)
    return
  end
  setStatus(string.format("%dx for %s, profit %s", best.quantity, ns.Money(best.buyout), ns.Money(best.profit)))
  setAction({
    label = string.format("Buy %dx for %s", best.quantity, ns.Money(best.buyout)),
    run = function()
      if GetMoney() < best.buyout then
        setStatus("Not enough gold.")
        return
      end
      pendingItemPurchase = {
        auctionID = best.auctionID, itemID = entry.itemID, quantity = best.quantity, cost = best.buyout,
      }
      AH.PlaceBid(best.auctionID, best.buyout)
      setAction(nil)
      setStatus("Buying...")
    end,
  })
end

local function onCommodityResults(itemID)
  local entry = selected
  if not entry or itemID ~= entry.itemID then
    return
  end
  local resale, maxBuy = limitsFor(entry)
  if not maxBuy then
    setStatus("No resale value for this item any more.")
    return
  end
  local quantity, total, profit = 0, 0, 0
  for i = 1, AH.GetNumCommoditySearchResults(itemID) do
    local info = AH.GetCommoditySearchResultInfo(itemID, i)
    if not info or info.unitPrice > maxBuy then
      break
    end
    if not info.containsOwnerItem then
      quantity = quantity + info.quantity
      total = total + info.quantity * info.unitPrice
      profit = profit + info.quantity * (resale - info.unitPrice)
    end
  end
  if quantity == 0 then
    setStatus("Nothing under your max price any more.")
    return
  end
  if profit < ns.db.minProfit then
    belowMinimum(profit)
    return
  end
  setStatus(string.format("%d available for ~%s, profit ~%s", quantity, ns.Money(total), ns.Money(profit)))
  setAction({
    label = string.format("Buy %d for ~%s", quantity, ns.Money(total)),
    run = function()
      if GetMoney() < total then
        setStatus("Not enough gold.")
        return
      end
      pendingCommodity = { itemID = itemID, quantity = quantity, maxBuy = maxBuy, resale = resale }
      AH.StartCommoditiesPurchase(itemID, quantity)
      setAction(nil)
      setStatus("Getting final price...")
    end,
  })
end

local function onCommodityPrice(unitPrice, totalPrice)
  local pending = pendingCommodity
  if not pending then
    return
  end
  local profit = pending.resale * pending.quantity - totalPrice
  if unitPrice > pending.maxBuy or profit < ns.db.minProfit then
    AH.CancelCommoditiesPurchase()
    pendingCommodity = nil
    setStatus(string.format("Price moved to %s each (profit %s); cancelled.", ns.Money(unitPrice), ns.Money(profit)))
    return
  end
  setAction({
    label = string.format("Confirm %d for %s", pending.quantity, ns.Money(totalPrice)),
    run = function()
      AH.ConfirmCommoditiesPurchase(pending.itemID, pending.quantity)
      pendingCommodityPurchase = { itemID = pending.itemID, quantity = pending.quantity, cost = totalPrice }
      pendingCommodity = nil
      setAction(nil)
      setStatus("Buying...")
    end,
  })
  setStatus(string.format("Final: %s total, profit %s. Click Confirm.", ns.Money(totalPrice), ns.Money(profit)))
end

local function onPurchaseDone(success)
  setStatus(success and "Bought. Checking for more..." or "Purchase failed.")
  if selected then
    AH.SendSearchQuery(selected.itemKey, sorts("Buyout"), true)
  end
end

-- Frame construction ---------------------------------------------------------------------

local function createRow(index)
  local row = CreateFrame("Button", nil, frame)
  row:SetSize(FRAME_WIDTH - 24, ROW_HEIGHT)
  row:SetPoint("TOPLEFT", frame, "TOPLEFT", 12, -LIST_TOP - (index - 1) * ROW_HEIGHT)

  if index % 2 == 0 then
    local stripe = row:CreateTexture(nil, "BACKGROUND")
    stripe:SetAllPoints()
    stripe:SetColorTexture(1, 1, 1, 0.03)
  end
  row.selected = row:CreateTexture(nil, "BORDER")
  row.selected:SetAllPoints()
  row.selected:SetColorTexture(1, 0.82, 0, 0.18)
  row.selected:Hide()
  row:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight", "ADD")

  row.icon = row:CreateTexture(nil, "ARTWORK")
  row.icon:SetSize(ROW_HEIGHT - 4, ROW_HEIGHT - 4)
  row.icon:SetPoint("LEFT", 4, 0)

  row.cells = {}
  for _, column in ipairs(COLUMNS) do
    local cell = row:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
    cell:SetPoint("LEFT", column.x, 0)
    cell:SetWidth(column.width)
    cell:SetJustifyH(column.justify)
    cell:SetWordWrap(false)
    row.cells[column.key] = cell
  end

  row:SetScript("OnClick", function(self)
    if self.entry then
      inspect(self.entry)
    end
  end)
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
  return row
end

local function createHeader(column)
  local button = CreateFrame("Button", nil, frame)
  button:SetSize(column.width, 18)
  button:SetPoint("TOPLEFT", frame, "TOPLEFT", 12 + column.x, -LIST_TOP + 20)
  local text = button:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  text:SetAllPoints()
  text:SetJustifyH(column.justify)
  text:SetText(column.title)
  button.text = text
  if column.key ~= "name" then
    button:SetScript("OnClick", function()
      sortKey = column.key
      offset = 0
      frame.refreshHeaders()
      markDirty()
    end)
  end
  button.key = column.key
  button.title = column.title
  return button
end

local function labelled(text, anchor, x)
  local label = frame:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  label:SetPoint("LEFT", anchor, "RIGHT", x, 0)
  label:SetText(text)
  return label
end

local function createEditBox(width, anchor, x, getText, apply)
  local box = CreateFrame("EditBox", nil, frame, "InputBoxTemplate")
  box:SetSize(width, 20)
  box:SetPoint("LEFT", anchor, "RIGHT", x, 0)
  box:SetAutoFocus(false)
  local function commit(self)
    if apply(self:GetText()) then
      ns.SettingsChanged()
    else
      self:SetText(getText())
    end
    self:ClearFocus()
  end
  box:SetScript("OnEnterPressed", commit)
  box:SetScript("OnEscapePressed", function(self)
    self:SetText(getText())
    self:ClearFocus()
  end)
  box:SetScript("OnEditFocusLost", function(self)
    if self:GetText() ~= getText() then
      commit(self)
    end
  end)
  box.reset = function()
    box:SetText(getText())
  end
  return box
end

local function createSettingsRow()
  local anchor = frame:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  anchor:SetPoint("TOPLEFT", frame, "TOPLEFT", 16, -34)
  anchor:SetText("Min profit")

  local minProfit = createEditBox(64, anchor, 8,
    function() return ns.MoneyText(ns.db.minProfit) end,
    function(text)
      local copper = ns.ParseMoney(text)
      if copper and copper >= 0 then
        ns.db.minProfit = copper
        return true
      end
    end)

  local marginLabel = labelled("Margin %", minProfit, 16)
  local margin = createEditBox(34, marginLabel, 8,
    function() return tostring(math.floor(ns.db.margin * 100 + 0.5)) end,
    function(text)
      local value = tonumber(text)
      if value and value >= 0 and value < 90 then
        ns.db.margin = value / 100
        return true
      end
    end)

  local confLabel = labelled("Min confidence %", margin, 16)
  local conf = createEditBox(34, confLabel, 8,
    function() return tostring(math.floor(ns.db.minConfidence * 100 + 0.5)) end,
    function(text)
      local value = tonumber(text)
      if value and value >= 0 and value <= 100 then
        ns.db.minConfidence = value / 100
        return true
      end
    end)

  local vendor = CreateFrame("CheckButton", nil, frame, "UICheckButtonTemplate")
  vendor:SetSize(24, 24)
  vendor:SetPoint("LEFT", conf, "RIGHT", 14, 0)
  vendor:SetScript("OnClick", function(self)
    ns.db.vendorFlips = self:GetChecked() and true or false
    ns.SettingsChanged()
  end)
  labelled("Vendor flips", vendor, 2)

  frame.refreshSettings = function()
    minProfit.reset()
    margin.reset()
    conf.reset()
    vendor:SetChecked(ns.db.vendorFlips)
  end
end

local function savePosition()
  local point, _, relativePoint, x, y = frame:GetPoint(1)
  ns.db.position = { point, relativePoint, x, y }
end

local function createFrame()
  local parent = AuctionHouseFrame or UIParent
  frame = CreateFrame("Frame", "AuctionGoblinSniperFrame", parent, "BasicFrameTemplateWithInset")
  frame:SetSize(FRAME_WIDTH, LIST_TOP + ROW_COUNT * ROW_HEIGHT + 104)
  local position = ns.db.position
  if position then
    frame:SetPoint(position[1], UIParent, position[2], position[3], position[4])
  elseif parent == UIParent then
    frame:SetPoint("CENTER")
  else
    frame:SetPoint("TOPLEFT", parent, "TOPRIGHT", 4, 0)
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
    savePosition()
  end)
  frame:SetScript("OnShow", markDirty)

  frame.title = frame:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
  frame.title:SetPoint("TOP", 0, -5)

  createSettingsRow()

  local headers = {}
  for _, column in ipairs(COLUMNS) do
    headers[#headers + 1] = createHeader(column)
  end
  frame.refreshHeaders = function()
    for _, header in ipairs(headers) do
      header.text:SetText(header.key == sortKey and ("|cffffffff" .. header.title .. "|r") or header.title)
    end
  end

  for i = 1, ROW_COUNT do
    rows[i] = createRow(i)
  end

  frame:SetScript("OnMouseWheel", function(_, delta)
    offset = math.max(0, math.min(offset - delta * 4, math.max(0, #entries - ROW_COUNT)))
    markDirty()
  end)

  local listBottom = -LIST_TOP - ROW_COUNT * ROW_HEIGHT
  frame.range = frame:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
  frame.range:SetPoint("TOPRIGHT", frame, "TOPRIGHT", -16, listBottom - 4)

  frame.detail = frame:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
  frame.detail:SetPoint("TOPLEFT", frame, "TOPLEFT", 16, listBottom - 20)
  frame.detail:SetPoint("RIGHT", frame, "RIGHT", -16, 0)
  frame.detail:SetJustifyH("LEFT")

  frame.status = frame:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  frame.status:SetPoint("BOTTOMLEFT", 16, 42)
  frame.status:SetPoint("BOTTOMRIGHT", -16, 42)
  frame.status:SetJustifyH("LEFT")

  frame.scan = CreateFrame("Button", nil, frame, "UIPanelButtonTemplate")
  frame.scan:SetSize(100, 24)
  frame.scan:SetPoint("BOTTOMLEFT", 12, 12)
  frame.scan:SetText("Scan")
  frame.scan:SetScript("OnClick", function()
    if scan.active then
      stopScan(string.format("Stopped: %d items checked, %d deals.", scan.processed, #entries))
    else
      startScan()
    end
  end)

  local market = CreateFrame("Button", nil, frame, "UIPanelButtonTemplate")
  market:SetSize(80, 24)
  market:SetPoint("LEFT", frame.scan, "RIGHT", 4, 0)
  market:SetText("Market")
  market:SetScript("OnClick", function()
    if ns.ToggleMarket then
      ns.ToggleMarket()
    end
  end)

  frame.buy = CreateFrame("Button", nil, frame, "UIPanelButtonTemplate")
  frame.buy:SetSize(300, 24)
  frame.buy:SetPoint("BOTTOMRIGHT", -12, 12)
  frame.buy:SetScript("OnClick", function()
    if action then
      action.run()
    end
  end)

  frame.refreshSettings()
  frame.refreshHeaders()
  setAction(nil)
  setDetail(nil)
end

local function updateTitle()
  local house, houseID = ns.House()
  local age = ns.DataAgeHours()
  if house then
    frame.title:SetText(string.format("AuctionGoblin Sniper  |cffaaaaaa%s (%d), data %s old|r",
      house.name or "?", houseID, age and string.format("%.1fh", age) or "?"))
  else
    frame.title:SetText("AuctionGoblin Sniper  |cffff6060no collector data|r")
  end
end

local function open()
  if not frame then
    createFrame()
  end
  updateTitle()
  if not scan.active and scan.processed == 0 then
    seedFromCollector()
  end
  frame:Show()
end

-- Load an item's live listings in the sniper (used by the Market window). Needs the AH open.
function ns.SniperInspect(itemID)
  if not (AuctionHouseFrame and AuctionHouseFrame:IsShown()) then
    ns.msg("open the auction house to buy.")
    return
  end
  open()
  local resale, maxBuy, reason = ns.Evaluate(itemID, false)
  local s = ns.Signal(itemID)
  if s and s.action == "BUY" then
    -- Use the trend signal's limit, so the Market window and the sniper agree.
    resale = math.floor(s.fair * (1 - ns.Cut()))
    maxBuy = s.buyBelow
    reason = string.format("trend: %.0f%% vs normal", ns.PercentVsNormal(s))
  end
  inspect({
    itemID = itemID,
    itemKey = AH.MakeItemKey(itemID),
    price = 0,
    quantity = 0,
    resale = resale or 0,
    maxBuy = maxBuy or 0,
    each = 0,
    upTo = 0,
    reason = reason,
    source = "market",
  })
end

function ns.ToggleSniper()
  if not AH then
    ns.msg("this client has no C_AuctionHouse API.")
    return
  end
  if frame and frame:IsShown() then
    frame:Hide()
  else
    open()
  end
end

-- Events -----------------------------------------------------------------------------------

local events = CreateFrame("Frame")
for _, event in ipairs({
  "AUCTION_HOUSE_SHOW",
  "AUCTION_HOUSE_CLOSED",
  "AUCTION_HOUSE_BROWSE_RESULTS_UPDATED",
  "AUCTION_HOUSE_BROWSE_RESULTS_ADDED",
  "ITEM_SEARCH_RESULTS_UPDATED",
  "COMMODITY_SEARCH_RESULTS_UPDATED",
  "COMMODITY_PRICE_UPDATED",
  "COMMODITY_PRICE_UNAVAILABLE",
  "COMMODITY_PURCHASE_SUCCEEDED",
  "COMMODITY_PURCHASE_FAILED",
  "AUCTION_HOUSE_PURCHASE_COMPLETED",
  "GET_ITEM_INFO_RECEIVED",
}) do
  events:RegisterEvent(event)
end

events:SetScript("OnEvent", function(_, event, ...)
  if event == "AUCTION_HOUSE_SHOW" then
    scan.processed = 0
    open()
  elseif event == "AUCTION_HOUSE_CLOSED" then
    pendingItemPurchase, pendingCommodityPurchase = nil, nil
    if scan.active then
      stopScan("")
    end
    scan.processed = 0
    selected = nil
    pendingCommodity = nil
    setAction(nil)
    if frame then
      frame:Hide()
    end
  elseif event == "AUCTION_HOUSE_BROWSE_RESULTS_UPDATED" or event == "AUCTION_HOUSE_BROWSE_RESULTS_ADDED" then
    if scan.active then
      queueNewBrowseResults()
    end
  elseif event == "ITEM_SEARCH_RESULTS_UPDATED" then
    onItemResults(...)
  elseif event == "COMMODITY_SEARCH_RESULTS_UPDATED" then
    onCommodityResults(...)
  elseif event == "COMMODITY_PRICE_UPDATED" then
    onCommodityPrice(...)
  elseif event == "COMMODITY_PRICE_UNAVAILABLE" then
    pendingCommodity = nil
    setStatus("Price unavailable; try again.")
  elseif event == "COMMODITY_PURCHASE_SUCCEEDED" then
    local done = pendingCommodityPurchase
    if done then
      ns.RecordPurchase(done.itemID, done.quantity, done.cost)
      pendingCommodityPurchase = nil
    end
    onPurchaseDone(true)
  elseif event == "AUCTION_HOUSE_PURCHASE_COMPLETED" then
    local auctionID = ...
    local done = pendingItemPurchase
    -- Only log the auction this window bid on, not a purchase made elsewhere in the AH UI.
    if done and (auctionID == nil or auctionID == done.auctionID) then
      ns.RecordPurchase(done.itemID, done.quantity, done.cost)
      pendingItemPurchase = nil
    end
    onPurchaseDone(true)
  elseif event == "COMMODITY_PURCHASE_FAILED" then
    pendingCommodityPurchase = nil
    onPurchaseDone(false)
  elseif event == "GET_ITEM_INFO_RECEIVED" then
    local itemID = ...
    if frame and frame:IsShown() and isVisible(itemID) then
      markDirty()
    end
  end
end)
