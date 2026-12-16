"""Drive Sniper.lua through a simulated scan in Lua 5.1 with a stubbed WoW UI and AH API."""

from pathlib import Path

import pytest
from lupa.lua51 import LuaRuntime

ADDON = Path(__file__).resolve().parent.parent / "addon" / "AuctionGoblin"

STUBS = """
frames = {}
local function stub(name)
  local obj = { scripts = {}, shown = true }
  setmetatable(obj, { __index = function(t, key)
    return function() end
  end })
  obj.SetScript = function(self, script, fn) self.scripts[script] = fn end
  obj.IsShown = function(self) return self.shown end
  obj.Show = function(self) self.shown = true end
  obj.Hide = function(self) self.shown = false end
  obj.SetShown = function(self, v) self.shown = v and true or false end
  obj.CreateFontString = function() return stub() end
  obj.CreateTexture = function() return stub() end
  obj.SetText = function(self, text) self.text = text end
  obj.GetText = function(self) return self.text or "" end
  obj.GetChecked = function() return true end
  return obj
end
function CreateFrame(kind, name)
  local f = stub()
  f.kind = kind
  frames[#frames + 1] = f
  if name then _G[name] = f end
  return f
end
function fire(event, ...)
  for _, f in ipairs(frames) do
    if f.scripts.OnEvent then f.scripts.OnEvent(f, event, ...) end
  end
end
function tick()
  for _, f in ipairs(frames) do
    if f.scripts.OnUpdate and f.shown then f.scripts.OnUpdate(f, 0.016) end
  end
end
now = 0
function GetTime() return now end
function GetServerTime() return 1800000000 end
function GetMoney() return 10000000 end
function wipe(t) for k in pairs(t) do t[k] = nil end return t end
debugprofilestop = nil  -- use the fixed per-frame fallback so the test is deterministic
SlashCmdList = {}
function print() end
GameTooltip = stub()
UIParent = stub()
AuctionHouseFrame = stub()
C_Item = {
  IsItemDataCachedByID = function() return false end,
  GetItemInfo = function() error("scan must not force item data loads") end,
  GetItemNameByID = function(id) return "Item " .. id end,
  GetItemIconByID = function() return 1 end,
}

-- 2,000 items: every 10th is listed at 10% of its 10g market value.
results = {}
for i = 1, 2000 do
  local price = (i % 10 == 0) and 10000 or 100000
  results[i] = { itemKey = { itemID = i }, minPrice = price, totalQuantity = 1 }
end
visible = 0
browseQueries = 0
C_AuctionHouse = {
  SendBrowseQuery = function() browseQueries = browseQueries + 1; visible = 500 end,
  RequestMoreBrowseResults = function() visible = math.min(visible + 500, #results) end,
  HasFullBrowseResults = function() return visible >= #results end,
  IsThrottledMessageSystemReady = function() return true end,
  GetBrowseResults = function()
    local page = {}
    for i = 1, visible do page[i] = results[i] end
    return page
  end,
  MakeItemKey = function(id) return { itemID = id } end,
}

items = {}
for i = 1, 2000 do items[i] = { 100000, 100000, 5, 3, 0.9 } end
AuctionGoblinData = {
  generated = 1800000000,
  houses = { [111] = { name = "AH", cut = 0.05, items = items, deals = {} } },
}
"""


@pytest.fixture
def lua():
    runtime = LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(STUBS)
    ns = runtime.table()
    load = runtime.eval("loadstring")
    for name in ("Core.lua", "Sniper.lua"):
        load((ADDON / name).read_text(), name)("AuctionGoblin", ns)
    runtime.globals().ns = ns
    runtime.execute('fire("ADDON_LOADED", "AuctionGoblin")')
    # Count evaluations to prove each result is checked once, not once per page.
    runtime.execute(
        """
        evaluations = 0
        local original = ns.Evaluate
        ns.Evaluate = function(...) evaluations = evaluations + 1; return original(...) end
        """
    )
    return runtime


def run_scan(lua, max_ticks=500):
    """Open the AH, click Scan, and tick frames until the scan finishes."""
    lua.execute(
        """
        local request = C_AuctionHouse.RequestMoreBrowseResults
        C_AuctionHouse.RequestMoreBrowseResults = function()
          request()
          fire("AUCTION_HOUSE_BROWSE_RESULTS_ADDED")
        end
        """
    )
    lua.execute('fire("AUCTION_HOUSE_SHOW")')
    lua.execute("AuctionGoblinSniperFrame.scan.scripts.OnClick()")
    lua.execute('fire("AUCTION_HOUSE_BROWSE_RESULTS_UPDATED")')
    for ticks in range(1, max_ticks + 1):
        lua.execute("now = now + 0.1; tick()")
        if lua.eval("AuctionGoblinSniperFrame.scan.text") == "Scan":
            return ticks
    raise AssertionError("scan never finished")


def test_scan_checks_every_item_exactly_once_and_finds_deals(lua):
    ticks = run_scan(lua)

    assert lua.eval("evaluations") == 2000
    status = lua.eval("AuctionGoblinSniperFrame.status.text")
    assert "2000 items checked, 200 deals" in status
    # Fallback budget is 150 results per frame, so 2,000 results need at least 14 frames.
    assert ticks >= 14


def test_one_gold_minimum_filters_small_flips(lua):
    lua.execute(
        """
        -- Resale is 9.5g (10g market minus 5% cut). Item 20 now makes only 50s.
        results[20].minPrice = 90000
        ns.db.margin = 0
        """
    )

    run_scan(lua)

    status = lua.eval("AuctionGoblinSniperFrame.status.text")
    # Of the 200 discounted items, item 20 is now under the 1g minimum.
    assert "199 deals" in status
