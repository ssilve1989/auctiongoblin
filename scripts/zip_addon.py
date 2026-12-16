"""Zip addon/AuctionGoblin into dist/AuctionGoblin-addon.zip (unzips straight into AddOns/)."""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADDON = ROOT / "addon" / "AuctionGoblin"
OUT = ROOT / "dist" / "AuctionGoblin-addon.zip"

OUT.parent.mkdir(exist_ok=True)
with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
    for path in sorted(ADDON.rglob("*")):
        if path.is_file():
            zf.write(path, Path("AuctionGoblin") / path.relative_to(ADDON))
print(OUT)
