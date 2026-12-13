-- Adds market value, sell rate and confidence lines to item tooltips.
local _, ns = ...

local GREY = { 0.6, 0.6, 0.6 }
local GOLD = { 1, 0.82, 0 }

local function confidenceColor(confidence)
  if confidence >= 0.7 then
    return "|cff00ff00"
  elseif confidence >= 0.4 then
    return "|cffffff00"
  end
  return "|cffff6060"
end

local function addLines(tooltip, itemID)
  if not itemID or not ns.db then
    return
  end
  local value = ns.GetValue(itemID)
  if not value then
    return
  end
  tooltip:AddDoubleLine("AW market",
    ns.Money(value.market) .. "  " .. confidenceColor(value.confidence)
      .. string.format("(%.0f%%)", value.confidence * 100) .. "|r",
    GOLD[1], GOLD[2], GOLD[3], 1, 1, 1)
  tooltip:AddDoubleLine(
    string.format("AW min / listed / sold per day"),
    string.format("%s / %d / %.1f", ns.Money(value.minBuyout), value.quantity, value.soldPerDay),
    GREY[1], GREY[2], GREY[3], 1, 1, 1)
  tooltip:Show()
end

local function itemIDFromLink(link)
  if not link then
    return nil
  end
  return tonumber(string.match(link, "item:(%d+)"))
end

if TooltipDataProcessor and Enum and Enum.TooltipDataType and Enum.TooltipDataType.Item then
  TooltipDataProcessor.AddTooltipPostCall(Enum.TooltipDataType.Item, function(tooltip, data)
    if tooltip == GameTooltip or tooltip == ItemRefTooltip then
      addLines(tooltip, data and data.id)
    end
  end)
else
  local function onSetItem(tooltip)
    local _, link = tooltip:GetItem()
    addLines(tooltip, itemIDFromLink(link))
  end
  GameTooltip:HookScript("OnTooltipSetItem", onSetItem)
  ItemRefTooltip:HookScript("OnTooltipSetItem", onSetItem)
end
