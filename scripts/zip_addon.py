"""Zip addon/AuctionWhore into dist/AuctionWhore-addon.zip (unzips straight into AddOns/)."""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADDON = ROOT / "addon" / "AuctionWhore"
OUT = ROOT / "dist" / "AuctionWhore-addon.zip"

OUT.parent.mkdir(exist_ok=True)
with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
    for path in sorted(ADDON.rglob("*")):
        if path.is_file():
            zf.write(path, Path("AuctionWhore") / path.relative_to(ADDON))
print(OUT)
