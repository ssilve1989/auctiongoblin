# PyInstaller spec: one-file console executable for the collector.


a = Analysis(
    ["src/auctionwhore/__main__.py"],
    pathex=["src"],
    excludes=["tkinter", "unittest", "pydoc"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="auctionwhore",
    console=True,
    upx=False,
    target_arch=None,
)
