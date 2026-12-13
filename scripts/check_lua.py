"""Syntax-check every .lua file under the given folders (WoW can't be run in CI)."""

import sys
from pathlib import Path

from luaparser import ast


def main(folders: list[str]) -> int:
    failed = 0
    for folder in folders:
        for path in sorted(Path(folder).rglob("*.lua")):
            try:
                ast.parse(path.read_text(encoding="utf-8"))
            except ast.SyntaxException as exc:
                failed += 1
                print(f"FAIL {path}: {exc}")
            else:
                print(f"ok   {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or ["addon"]))
