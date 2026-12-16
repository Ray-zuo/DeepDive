"""Standalone entry point for DeepDive.exe (PyInstaller frozen build).

Zero API keys or user credentials are ever bundled. Settings live strictly in
%USERPROFILE%\\.deepdive\\settings.json.
"""
from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()
    if "--fast-mcp" in sys.argv[1:]:
        from freefall.mcp.fast_win import main as mcp_main

        rest = [a for a in sys.argv[1:] if a != "--fast-mcp"]
        return mcp_main(rest)
    if "--overlay-serve" in sys.argv[1:]:
        from freefall.win_overlay import main as ov_main

        rest = [a for a in sys.argv[1:] if a != "--overlay-serve"]
        return ov_main(["--serve", *rest])
    from freefall.win_ui import main as ui_main

    return ui_main()


if __name__ == "__main__":
    raise SystemExit(main())
