#!/usr/bin/env python3
"""Render the app icon in a given accent colour.

    make_icon.py <theme name | #hex accent> <output.icns | output.ico>

Used by build_app.sh (macOS .icns), the Windows build (.ico), and
restyle_icon.sh when repainting an existing bundle. The drawing itself lives
in aax_converter_app.py so that the running app can repaint its own icon when
you change the theme -- this is just the command line way in.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aax_converter_app import THEMES, DEFAULT_THEME, build_icns, build_ico


def resolve_accent(value: str) -> str:
    """A hex colour, or the accent of a named theme."""
    if value.startswith("#"):
        return value
    return THEMES.get(value, THEMES[DEFAULT_THEME])[0]


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__.strip())
        sys.exit(2)
    colour = resolve_accent(sys.argv[1])
    dest = Path(sys.argv[2])
    if dest.suffix.lower() == ".ico":
        build_ico(colour, dest)
    else:
        build_icns(colour, dest)
    print(f"   icon rendered in {sys.argv[1]} ({colour}) -> {dest.name}")
