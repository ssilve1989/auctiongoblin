# PyInstaller spec: one-file executable for the collector app (window + CLI).


a = Analysis(
    ["src/auctionwhore/__main__.py"],
    pathex=["src"],
    datas=[("src/auctionwhore/dashboard.html", "auctionwhore")],
    excludes=["tkinter", "unittest", "pydoc"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="auctionwhore",
    # Still a console program, so CLI commands print in a terminal. Double-clicked, the
    # console window it gets is hidden at once; a terminal's console is left alone.
    console=True,
    hide_console="hide-early",
    upx=False,
    target_arch=None,
)
