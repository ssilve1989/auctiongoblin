"""Run the addon's Core.lua in real Lua 5.1 (WoW's version) with the WoW API stubbed."""

from pathlib import Path

import pytest
from lupa.lua51 import LuaRuntime

CORE = Path(__file__).resolve().parent.parent / "addon" / "AuctionGoblin" / "Core.lua"

WOW_STUBS = """
local frames = {}
function CreateFrame()
  local f = { scripts = {} }
  function f:RegisterEvent() end
  function f:UnregisterEvent() end
  function f:SetScript(name, fn) self.scripts[name] = fn end
  frames[#frames + 1] = f
  return f
end
function fireAddonLoaded()
  for _, f in ipairs(frames) do
    if f.scripts.OnEvent then f.scripts.OnEvent(f, "ADDON_LOADED", "AuctionGoblin") end
  end
end
SlashCmdList = {}
printed = {}
function print(text) printed[#printed + 1] = text end
function GetServerTime() return 1800003600 end
vendorPrices = {}
C_Item = {
  IsItemDataCachedByID = function(id) return vendorPrices[id] ~= nil end,
  GetItemInfo = function(id)
    return nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, vendorPrices[id]
  end,
}
AuctionGoblinData = {
  generated = 1800000000,
  houses = {
    [111] = { name = "Alliance", cut = 0.05, items = {
      [7] = { 100000, 90000, 40, 12.5, 0.8 },   -- 10g market, confident
      [8] = { 100000, 90000, 40, 0, 0.1 },      -- 10g market, low confidence
    }, deals = {} },
    [117] = { name = "Blackwater", cut = 0.15, items = { [7] = { 100000, 1, 1, 1, 0.9 } }, deals = {} },
  },
}
"""


@pytest.fixture
def lua():
    runtime = LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(WOW_STUBS)
    chunk = runtime.eval("loadstring")(CORE.read_text(), "Core.lua")
    ns = runtime.table()
    chunk("AuctionGoblin", ns)
    runtime.globals().fireAddonLoaded()
    runtime.globals().ns = ns
    return runtime


@pytest.mark.parametrize(
    ("text", "copper"),
    [
        ("1g", 10000),
        ("1g50s", 15000),
        ("1g 50s 25c", 15025),
        ("75s", 7500),
        ("20c", 20),
        ("1.5", 15000),
        ("2.5g", 25000),
        ("0", 0),
        ("", None),
        ("abc", None),
        ("1x", None),
        ("1g junk", None),
    ],
)
def test_parse_money(lua, text, copper):
    assert lua.eval(f"ns.ParseMoney({text!r})") == copper


@pytest.mark.parametrize(("copper", "text"), [(10000, "1g"), (15050, "1g50s50c"), (0, "0c"), (500, "5s")])
def test_money_text_round_trips(lua, copper, text):
    assert lua.eval(f"ns.MoneyText({copper})") == text
    assert lua.eval(f"ns.ParseMoney(ns.MoneyText({copper}))") == copper


def test_fresh_install_defaults_to_1g_per_purchase(lua):
    assert lua.eval("ns.db.minProfit") == 10000


def test_v1_per_unit_setting_is_migrated():
    runtime = LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(WOW_STUBS)
    runtime.execute("AuctionGoblinDB = { minProfit = 100, margin = 0.2 }")
    ns = runtime.table()
    runtime.eval("loadstring")(CORE.read_text(), "Core.lua")("AuctionGoblin", ns)
    runtime.globals().fireAddonLoaded()

    assert ns.db.minProfit == 10000
    assert ns.db.margin == 0.2  # other settings untouched


def test_evaluate_uses_market_after_cut_and_margin(lua):
    resale, max_buy, reason = lua.eval("ns.Evaluate(7, true)")

    assert resale == 95000  # 10g minus 5% cut
    assert max_buy == int(95000 * 0.85)
    assert reason == "market"


def test_evaluate_ignores_low_confidence_market(lua):
    assert lua.eval("ns.Evaluate(8, true)") == (None, None, None)


def test_vendor_price_wins_when_higher_and_cached(lua):
    lua.execute("vendorPrices[8] = 500")

    resale, max_buy, reason = lua.eval("ns.Evaluate(8, true)")

    assert (resale, max_buy, reason) == (500, 499, "vendor")


def test_vendor_flips_can_be_turned_off(lua):
    lua.execute("vendorPrices[8] = 500; ns.db.vendorFlips = false")

    assert lua.eval("ns.Evaluate(8, true)") == (None, None, None)


def test_house_switch_changes_cut(lua):
    SlashCmdList = lua.globals().SlashCmdList
    SlashCmdList.AUCTIONGOBLIN("house 117")

    resale, _, _ = lua.eval("ns.Evaluate(7, true)")

    assert resale == 85000  # Blackwater 15% cut


def test_minprofit_slash_command_accepts_gold_text(lua):
    lua.globals().SlashCmdList.AUCTIONGOBLIN("minprofit 2g50s")

    assert lua.eval("ns.db.minProfit") == 25000
