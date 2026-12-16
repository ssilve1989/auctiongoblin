"""Copy the addon into the local WoW Forever AddOns folder, keeping any existing Data.lua."""

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "addon" / "AuctionGoblin"
CANDIDATES = [
    Path("/Applications/World of Warcraft/_forever_/Interface/AddOns"),
    Path("C:/Program Files (x86)/World of Warcraft/_forever_/Interface/AddOns"),
    Path("C:/Program Files/World of Warcraft/_forever_/Interface/AddOns"),
]

addons = next((p for p in CANDIDATES if p.is_dir()), None)
if addons is None:
    sys.exit("Could not find the WoW Forever AddOns folder.")

target = addons / "AuctionGoblin"
target.mkdir(exist_ok=True)
for path in SOURCE.iterdir():
    if path.name == "Data.lua" and (target / "Data.lua").exists():
        continue  # keep the collector's real prices
    shutil.copy2(path, target / path.name)
print(f"installed to {target}")
