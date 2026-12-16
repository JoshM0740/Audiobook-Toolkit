#!/usr/bin/env python3
"""
Audiobook Toolkit
=================

A standalone dark-mode macOS GUI for working with Audible AAX audiobooks:

  1. Batch AAX -> M4B   lossless stream-copy decryption, chapters preserved,
                        cover art extracted and re-injected with AtomicParsley.
  2. MP3 -> M4B         AAC re-encode into a proper audiobook, with artwork,
                        tags and one chapter per file when combining.
  3. Merge              lossless multi-part stitching (MP4Box for .m4b,
                        FFmpeg concat demuxer for .mp3).

Everything is written to the directory that holds this script
(the Audiobook-converter folder in your home directory).

All external tools run on background worker threads, so the interface stays
responsive; every subprocess is cancellable mid-run.

Requires: ffmpeg, ffprobe, AtomicParsley, MP4Box, whisper-cli -- bundled into
          the frozen app by bundle_tools.py, from Homebrew when run from source
          customtkinter, tkinterdnd2, Pillow (pip)
"""

from __future__ import annotations

import colorsys
import io
import json
import os
import queue
import re
import shlex
import struct
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

# ---------------------------------------------------------------------------
# Environment bootstrap -- must happen before anything looks for a binary.
# ---------------------------------------------------------------------------

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
MONO_FONT = "Menlo" if IS_MACOS else "Consolas"
HAND_CURSOR = "pointinghand" if IS_MACOS else "hand2"


def _no_window_kwargs() -> dict:
    """Stop Windows from flashing a console window whenever a CLI tool runs."""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def bundled_tools() -> Optional[str]:
    """The tools shipped inside the app bundle, if this is the frozen app.

    build_app.sh copies ffmpeg, ffprobe, AtomicParsley, MP4Box and whisper-cli
    into Contents/Resources/tools/bin on macOS, and the Windows installer places
    them into tools/bin beside the executable, so the app works on a computer
    that has never heard of Homebrew or PATH setup.
    """
    if not getattr(sys, "frozen", False):
        return None
    if IS_WINDOWS:
        exe_dir = Path(sys.executable).resolve().parent
        candidates = [exe_dir / "tools" / "bin"]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "tools" / "bin")
        for folder in candidates:
            if (folder / "ffmpeg.exe").exists():
                return str(folder)
        return None
    folder = Path(sys.executable).resolve().parent.parent / "Resources/tools/bin"
    return str(folder) if (folder / "ffmpeg").exists() else None


def bootstrap_path() -> None:
    """Guarantee the tool locations are on PATH (GUI apps inherit a bare PATH)."""
    wanted = [] if IS_WINDOWS else [
        "/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/bin", "/bin"
    ]
    inside = bundled_tools()
    if inside:
        wanted.insert(0, inside)
    sep = os.pathsep
    current = [p for p in os.environ.get("PATH", "").split(sep) if p]
    merged = [p for p in wanted if p not in current] + current
    os.environ["PATH"] = sep.join(merged)


bootstrap_path()


def subprocess_env() -> dict:
    """The environment external tools should run in.

    When frozen with PyInstaller the process inherits loader paths that point
    at the bundled Tcl/Tk/OpenSSL copies. Handing that environment to ffmpeg,
    AtomicParsley or MP4Box can make them pick up the wrong dynamic libraries,
    so restore the values from before launch (PyInstaller saves them as
    <VAR>_ORIG) and drop the interpreter-specific ones.
    """
    env = os.environ.copy()
    for var in ("DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH", "DYLD_INSERT_LIBRARIES",
                "LD_LIBRARY_PATH", "TCL_LIBRARY", "TK_LIBRARY", "TKPATH",
                "PYTHONHOME", "PYTHONPATH", "SSL_CERT_FILE"):
        original = env.pop(f"{var}_ORIG", None)
        if original:
            env[var] = original
        else:
            env.pop(var, None)
    env["PATH"] = os.environ.get("PATH", "")
    return env

import tkinter  # noqa: E402
import customtkinter as ctk  # noqa: E402
from tkinter import filedialog, messagebox  # noqa: E402
from PIL import Image, ImageDraw, ImageFilter  # noqa: E402
from tkinterdnd2 import DND_FILES, TkinterDnD  # noqa: E402

import audio_analysis  # noqa: E402
import advanced_editor  # noqa: E402

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

APP_NAME = "Audiobook Toolkit"
APP_VERSION = "1.2.2"
UPDATE_REPO = "JoshM0740/Audiobook-Toolkit"
UPDATE_API_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"


#: where a frozen app looks for its folder, best first. An existing one always
#: wins, so moving the project takes its settings, its logs and the 148 MB
#: listening model with it; on a Mac that has never run this -- anyone the disk
#: image was sent to -- none exist and the last is created, which is the one
#: the READ ME promises.
APP_DIR_CANDIDATES = (
    "Projects/audiobook-toolkit",
    "Projects/Audiobook-converter",
    "Desktop/Audiobook-converter",
)


def _windows_desktop() -> Path:
    """Return the user's real Windows Desktop folder (handles OneDrive redirection)."""
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", wintypes.BYTE * 8),
            ]

        folder_desktop = GUID(
            0xB4BFCC3A, 0xDB2C, 0x424C,
            (wintypes.BYTE * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
        )
        ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_desktop), 0, None, ctypes.byref(ptr)
        )
        if hr == 0 and ptr.value:
            resolved = Path(ptr.value)
            ctypes.windll.ole32.CoTaskMemFree(ptr)
            if resolved.is_dir():
                return resolved
    except Exception:
        pass
    for candidate in (Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"):
        if candidate.is_dir():
            return candidate
    return Path.home() / "Desktop"


def _resolve_app_dir() -> Path:
    """Where the project (and every finished conversion) lives.

    Running from source this is the script's own folder. Frozen into an .app
    bundle or Windows install __file__ points inside the app, so look for the
    project folder itself. AAX_TOOLKIT_DIR overrides both.
    """
    override = os.environ.get("AAX_TOOLKIT_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        if IS_WINDOWS:
            for folder in (
                Path.home() / "Projects" / "audiobook-toolkit",
                Path.home() / "Projects" / "Audiobook-converter",
                _windows_desktop() / "Audiobook-converter",
            ):
                if folder.is_dir():
                    return folder
            return _windows_desktop() / "Audiobook-converter"
        for candidate in APP_DIR_CANDIDATES:
            folder = Path.home() / candidate
            if folder.is_dir():
                return folder
        return Path.home() / APP_DIR_CANDIDATES[-1]
    return Path(__file__).resolve().parent


APP_DIR = _resolve_app_dir()
OUTPUT_DIR = APP_DIR                 # finished .m4b / .mp3 / merges land here;
                                     # changeable in the UI, see set_output_dir()
TEMP_DIR = APP_DIR / ".tmp"          # scratch space for extracted covers
LOG_DIR = APP_DIR / ".logs"
SETTINGS_FILE = APP_DIR / ".settings.json"

# Activation bytes belong to an individual Audible account, so they live in
# the untracked .settings.json rather than being baked into source control.
DEFAULT_ACTIVATION_BYTES = ""

AAX_EXTS = {".aax"}
AAXC_EXTS = {".aaxc"}
M4B_EXTS = {".m4b", ".m4a", ".mp4"}
MP3_EXTS = {".mp3"}

# Sources worth turning into an audiobook. The .m4b muxer refuses raw MP3
# streams ("codec not currently supported in container"), so going to .m4b
# always means re-encoding to AAC -- there is no lossless remux option.
MP3_IN_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac"}

AAX_TAB_NAME = "Batch AAX Converter"
MP3_TAB_NAME = "MP3 → M4B"
MERGE_TAB_NAME = "Merge Audiobooks"
# Advanced Editor and MP3 -> M4B are unified into one tab; keep the alias so
# internal callers and tests can address the same tab by either name.
EDITOR_TAB_NAME = MP3_TAB_NAME

M4B_QUALITY = {
    "AAC 64 kbps (spoken word)": "64k",
    "AAC 96 kbps (recommended)": "96k",
    "AAC 128 kbps (high)": "128k",
}
DEFAULT_M4B_QUALITY = "AAC 96 kbps (recommended)"

# Dark palette -------------------------------------------------------------
C_BG = "#0e1014"
C_PANEL = "#161a21"
C_PANEL2 = "#1d222c"
C_PANEL3 = "#242a36"
C_BORDER = "#2b3240"
C_TEXT = "#e7eaf0"
C_MUTED = "#8a93a6"
C_ACCENT = "#7c5cff"
C_ACCENT_HOVER = "#8f74ff"
C_OK = "#3ddc97"
C_WARN = "#ffb454"
C_ERR = "#ff6b6b"
C_ERR_HOVER = "#ff8585"
C_INFO = "#4aa8ff"
C_DROP_ACTIVE = "#1e1840"      # panel with an accent cast, for "drop here"

#: Selectable accent colours: (accent, hover, "drop here" tint).
THEMES = {
    "Violet": ("#7c5cff", "#8f74ff", "#1e1840"),
    "Blue":   ("#3d8bfd", "#5b9dff", "#141d33"),
    "Teal":   ("#12b3a8", "#25ccc0", "#0e2427"),
    "Green":  ("#35c46a", "#4ddc82", "#112417"),
    "Amber":  ("#f0a524", "#ffb84d", "#2a2010"),
    "Red":    ("#e5484d", "#f2666a", "#2a1417"),
    "Pink":   ("#e93d82", "#f5619b", "#2a1421"),
}
DEFAULT_THEME = "Violet"


def set_theme_colors(name: str) -> bool:
    """Point the accent constants at one of the themes.

    Widgets read these when they are built, so calling this before the window
    exists is enough; changing it later needs recolour_widgets() as well.
    """
    theme = THEMES.get(name)
    if not theme:
        return False
    global C_ACCENT, C_ACCENT_HOVER, C_DROP_ACTIVE
    C_ACCENT, C_ACCENT_HOVER, C_DROP_ACTIVE = theme
    return True


# ---------------------------------------------------------------------------
# The app icon
#
# Rendered here rather than in a build script so the running app can repaint
# its own icon when you change the theme. The art is deliberately full-bleed:
# macOS 26 masks every app icon to its own rounded shape, so any corner
# rounding of ours would sit inside that mask and read as a pale rim around the
# artwork. Filling the square edge to edge lets the colour run right out to the
# shape macOS draws.
# ---------------------------------------------------------------------------

#: (chunk type, pixel size) for the ICNS container. Written directly instead of
#: shelling out to iconutil, which on a Mac without the Xcode command line
#: tools is a stub that pops an "install developer tools" dialog.
ICNS_SLOTS = (("icp4", 16), ("icp5", 32), ("ic11", 32), ("ic12", 64),
              ("ic07", 128), ("ic13", 256), ("ic08", 256),
              ("ic14", 512), ("ic09", 512), ("ic10", 1024))


def icon_shade(hex_colour: str, lightness: float) -> tuple:
    """The same hue at a different lightness -- for the gradient ends."""
    raw = hex_colour.lstrip("#")
    r, g, b = (int(raw[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, _l, sat = colorsys.rgb_to_hls(r, g, b)
    r, g, b = colorsys.hls_to_rgb(h, lightness, sat)
    return (int(r * 255), int(g * 255), int(b * 255))


def render_app_icon(accent: str, size: int = 1024) -> Image.Image:
    """The icon art in one accent colour, opaque and full-bleed."""
    top, bottom = icon_shade(accent, 0.70), icon_shade(accent, 0.26)
    art = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(art)
    for y in range(size):
        t = y / (size - 1)
        draw.line([(0, y), (size, y)],
                  fill=tuple(int(top[i] + (bottom[i] - top[i]) * t)
                             for i in range(3)))

    # soft highlight across the top, over the whole square
    highlight = Image.new("L", (size, size), 0)
    ImageDraw.Draw(highlight).ellipse(
        [-size * 0.3, -size * 0.85, size * 1.3, size * 0.42], fill=42)
    art.paste(Image.new("RGB", (size, size), (255, 255, 255)), (0, 0), highlight)

    # the waveform, on its own layer so the bars keep their softness
    art = art.convert("RGBA")
    marks = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(marks)
    centre_x, centre_y = size / 2, size * 0.47
    heights = [0.14, 0.26, 0.40, 0.30, 0.52, 0.34, 0.44, 0.22, 0.12]
    bar_w, gap = size * 0.045, size * 0.0345
    total = len(heights) * bar_w + (len(heights) - 1) * gap
    x = centre_x - total / 2
    for height in heights:
        half = size * height / 2
        draw.rounded_rectangle([x, centre_y - half, x + bar_w, centre_y + half],
                               radius=bar_w / 2, fill=(255, 255, 255, 242))
        x += bar_w + gap
    draw.rounded_rectangle([size * 0.30, size * 0.755, size * 0.70, size * 0.805],
                           radius=size * 0.025, fill=(255, 255, 255, 235))
    art = Image.alpha_composite(art, marks)
    return art.convert("RGB")


def write_icns(art: Image.Image, destination: Path) -> None:
    """Write a PNG-based ICNS container -- no iconutil needed."""
    chunks = []
    for kind, pixels in ICNS_SLOTS:
        buffer = io.BytesIO()
        art.resize((pixels, pixels), Image.LANCZOS).save(buffer, format="PNG")
        payload = buffer.getvalue()
        chunks.append(kind.encode("ascii")
                      + struct.pack(">I", len(payload) + 8) + payload)
    body = b"".join(chunks)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"icns" + struct.pack(">I", len(body) + 8) + body)


def build_icns(accent: str, destination: Path) -> None:
    write_icns(render_app_icon(accent), destination)


def write_ico(art: Image.Image, destination: Path) -> None:
    """Write a multi-size Windows .ico file (16..256 px) from rendered artwork."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    art.convert("RGBA").save(destination, format="ICO", sizes=sizes)


def build_ico(accent: str, destination: Path) -> None:
    write_ico(render_app_icon(accent), destination)


def bundle_root() -> Optional[Path]:
    """The .app this is running from, or None when running as a script."""
    if not getattr(sys, "frozen", False):
        return None
    for parent in Path(sys.executable).resolve().parents:
        if parent.suffix == ".app":
            return parent
    return None


def codesign_usable() -> bool:
    """True when codesign is the real tool rather than the Xcode stub.

    On a Mac without the command line tools /usr/bin/codesign is a shim that
    pops a "install developer tools" dialog, which is not something to spring
    on someone for a cosmetic icon change.
    """
    try:
        done = subprocess.run(["/usr/bin/codesign", "-h"], capture_output=True,
                              text=True, timeout=15, env=subprocess_env())
    except Exception:
        return False
    blob = (done.stdout + done.stderr).lower()
    return "usage: codesign" in blob and "no developer tools" not in blob


def stage_icon_repaint(accent: str) -> tuple[bool, str]:
    """Arrange for the bundle's icon to be repainted once the app has quit.

    The icon lives inside the signed bundle, so replacing it means re-signing,
    and re-signing rewrites the very executable this process is running from --
    macOS will kill a process whose code pages stop matching their signature.
    So the artwork is rendered now and a small detached helper waits for this
    process to exit before swapping it in. The Dock icon of the running app is
    changed separately and immediately, which is what you actually look at.
    """
    bundle = bundle_root()
    if bundle is None:
        return False, "running from source, so there is no bundle icon"
    icns = bundle / "Contents" / "Resources" / "AppIcon.icns"
    if not icns.exists():
        return False, "the bundle has no AppIcon.icns"
    if not os.access(icns, os.W_OK) or not os.access(icns.parent, os.W_OK):
        return False, f"{bundle.name} is not writable"
    if not codesign_usable():
        return False, ("codesign is unavailable, so the bundle cannot be "
                       "re-signed after the swap")

    pending = APP_DIR / ".icon-pending"
    pending.mkdir(parents=True, exist_ok=True)
    staged = pending / "AppIcon.icns"
    try:
        write_icns(render_app_icon(accent), staged)
    except Exception as exc:
        return False, f"could not render the icon ({exc})"

    # One waiting helper is enough: a later theme change just overwrites the
    # staged artwork, and the helper reads it when the app finally exits.
    lock = pending / "helper.pid"
    try:
        running = int(lock.read_text().strip())
        os.kill(running, 0)
        return True, "queued (a helper is already waiting)"
    except Exception:
        pass

    script = pending / "apply.sh"
    script.write_text(f"""#!/bin/bash
# Waits for Audiobook Toolkit to quit, then swaps in the staged icon and
# re-signs the bundle. Written by the app; safe to delete.
set -u
APP={shlex.quote(str(bundle))}
ICNS="$APP/Contents/Resources/AppIcon.icns"
STAGED={shlex.quote(str(staged))}
PENDING={shlex.quote(str(pending))}
while kill -0 {os.getpid()} 2>/dev/null; do sleep 1; done
[ -f "$STAGED" ] || exit 0
cp "$ICNS" "$PENDING/AppIcon.previous.icns" 2>/dev/null
cp "$STAGED" "$ICNS" || exit 1
ok=""
for attempt in 1 2 3; do
    xattr -cr "$APP" 2>/dev/null
    if /usr/bin/codesign --force --deep --sign - "$APP" >/dev/null 2>&1; then
        report=$(/usr/bin/codesign --verify --deep --strict "$APP" 2>&1)
        if [ -z "$report" ]; then ok=yes; break; fi
        # An iCloud-synced folder (the Desktop, by default) stamps
        # com.apple.fileprovider onto the bundle and will not let xattr remove
        # it. That trips --verify with a "detritus" complaint even though the
        # signature itself is sound. Treating it as a failure would roll the
        # icon back on every theme change, forever.
        case "$report" in
            *detritus*|*"Finder information"*) ok=yes; break ;;
        esac
    fi
    sleep 1
done
if [ -z "$ok" ]; then
    # Leave the app exactly as it was rather than signature-broken.
    cp "$PENDING/AppIcon.previous.icns" "$ICNS" 2>/dev/null
    /usr/bin/codesign --force --deep --sign - "$APP" >/dev/null 2>&1
    echo "icon repaint failed; original restored" > "$PENDING/last-error.txt"
    rm -f "$PENDING/helper.pid"; exit 1
fi
touch "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" >/dev/null 2>&1
rm -f "$STAGED" "$PENDING/helper.pid" "$PENDING/last-error.txt"
""")
    script.chmod(0o755)
    try:
        child = subprocess.Popen(["/bin/bash", str(script)],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 stdin=subprocess.DEVNULL,
                                 start_new_session=True, env=subprocess_env())
        lock.write_text(str(child.pid))
    except Exception as exc:
        return False, f"could not start the helper ({exc})"
    return True, "queued"


#: Every colour option the widgets in this app actually use.
COLOUR_OPTIONS = (
    "fg_color", "hover_color", "text_color", "border_color", "progress_color",
    "button_color", "button_hover_color", "dropdown_fg_color",
    "dropdown_hover_color", "dropdown_text_color", "selected_color",
    "selected_hover_color", "unselected_color", "unselected_hover_color",
    "scrollbar_button_color", "scrollbar_button_hover_color", "checkmark_color",
    "placeholder_text_color", "text_color_disabled",
)


def recolour_widgets(widget, replacements: dict) -> int:
    """Swap old colours for new ones across a widget and its descendants.

    Colours are baked into each widget when it is created, so a live theme
    change means walking the tree. Comparing against the previous palette is
    what keeps this from touching anything that was never accent-coloured.
    """
    changed = 0
    for option in COLOUR_OPTIONS:
        try:
            current = widget.cget(option)
        except Exception:
            continue
        replacement = replacements.get(current if isinstance(current, str) else None)
        if replacement:
            try:
                widget.configure(**{option: replacement})
                changed += 1
            except Exception:
                pass
    try:
        children = widget.winfo_children()
    except Exception:
        children = []
    for child in children:
        changed += recolour_widgets(child, replacements)
    return changed

STATUS_COLORS = {
    "Queued": C_MUTED,
    "Probing": C_MUTED,
    "Working": C_INFO,
    "Cover": C_INFO,
    "Converting": C_INFO,
    "Encoding": C_INFO,
    "Merging": C_INFO,
    "Artwork": C_INFO,
    "Done": C_OK,
    "Failed": C_ERR,
    "Skipped": C_WARN,
    "Cancelled": C_WARN,
    "Unsupported": C_WARN,
}


# ---------------------------------------------------------------------------
# Tool discovery
# ---------------------------------------------------------------------------

def find_tool(*names: str) -> Optional[str]:
    """Locate an executable by any of its known names, PATH first then bundled/Homebrew."""
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    inside = bundled_tools()
    if IS_WINDOWS:
        prefixes = [inside] if inside else []
        for name in names:
            variants = (name, f"{name}.exe") if not name.lower().endswith(".exe") else (name,)
            for prefix in prefixes:
                for variant in variants:
                    candidate = os.path.join(prefix, variant)
                    if os.path.isfile(candidate):
                        return candidate
        return None
    for name in names:
        for prefix in ([inside] if inside else []) + [
                "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"]:
            candidate = os.path.join(prefix, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


#: which Homebrew formula provides each tool, for the "please install" prompt
BREW_FORMULAE = {"ffmpeg": "ffmpeg", "ffprobe": "ffmpeg",
                 "AtomicParsley": "atomicparsley", "MP4Box": "gpac"}

FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")
ATOMICPARSLEY = find_tool("AtomicParsley", "atomicparsley", "ap")
MP4BOX = find_tool("MP4Box", "mp4box")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

_NAT_RE = re.compile(r"(\d+)")


def natural_key(text: str):
    """Sort key that orders 'Part 2' before 'Part 10'."""
    return [int(p) if p.isdigit() else p.lower() for p in _NAT_RE.split(str(text))]


def sanitize_filename(name: str) -> str:
    name = re.sub(r"[/\\:\x00-\x1f]+", " ", str(name)).strip()
    name = re.sub(r"\s{2,}", " ", name)
    name = name.strip(" .")
    return name or "Untitled"


def unique_path(path: Path, taken: Iterable[Path] = ()) -> Path:
    """A path that is neither on disk nor in `taken`, appending ' (2)', ' (3)', …"""
    reserved = {Path(t) for t in taken}

    def free(candidate: Path) -> bool:
        return not candidate.exists() and candidate not in reserved

    if free(path):
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    for n in range(2, 1000):
        candidate = parent / f"{stem} ({n}){suffix}"
        if free(candidate):
            return candidate
    return parent / f"{stem} ({int(time.time())}){suffix}"


def human_duration(seconds: Optional[float]) -> str:
    if not seconds or seconds <= 0:
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"


def human_size(num_bytes: Optional[int]) -> str:
    if not num_bytes:
        return "--"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:,.0f} {unit}" if unit in ("B", "KB") else f"{value:,.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def elide(text: str, limit: int = 46) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def display_path(path: Path) -> str:
    """A path with the home folder shortened to ~, for showing in the UI."""
    text = str(path)
    home = str(Path.home())
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text


def load_settings() -> dict:
    """Read the saved preferences. Never raises; missing or broken means {}."""
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(values: dict) -> bool:
    """Merge `values` into the settings file. Returns False if it could not."""
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        merged = load_settings()
        merged.update(values)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, indent=2, sort_keys=True)
        return True
    except OSError:
        return False


def folder_problem(path: Path) -> str:
    """Empty string when files can actually be created in `path`.

    os.access lies under macOS privacy protection, so this writes a probe file
    rather than asking permission questions and hoping.
    """
    if not path.exists():
        return "the folder no longer exists"
    if not path.is_dir():
        return "that is a file, not a folder"
    probe = path / f".aax_toolkit_write_test_{os.getpid()}"
    try:
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("ok")
    except OSError as exc:
        return f"cannot write there ({exc.strerror or exc})"
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    return ""


def set_output_dir(path: Path) -> Path:
    """Point every future conversion at `path`."""
    global OUTPUT_DIR
    OUTPUT_DIR = Path(path).expanduser().resolve()
    return OUTPUT_DIR


def reveal_in_finder(path: Path) -> None:
    if IS_WINDOWS:
        os.startfile(str(path))
        return
    subprocess.Popen(["open", str(path)], env=subprocess_env())


def quote_cmd(cmd: Iterable[str]) -> str:
    """Render a command list the way you would type it into zsh."""
    out = []
    for part in cmd:
        part = str(part)
        out.append(f'"{part}"' if (" " in part or "'" in part) else part)
    return " ".join(out)


# ---------------------------------------------------------------------------
# Media probing
# ---------------------------------------------------------------------------

@dataclass
class MediaInfo:
    duration: float = 0.0
    chapters: int = 0
    title: str = ""
    author: str = ""
    album: str = ""
    year: str = ""
    bitrate: int = 0
    size: int = 0
    codec: str = ""
    has_cover: bool = False
    error: str = ""


def ffmeta_escape(value: str) -> str:
    """Escape a value for an ffmetadata file (= ; # \\ and newlines are special)."""
    out = str(value)
    for char in ("\\", "=", ";", "#"):
        out = out.replace(char, "\\" + char)
    return out.replace("\n", " ").replace("\r", " ")


def write_chapter_metadata(dest: Path, parts: list, title: str = "",
                           author: str = "", album: str = "") -> int:
    """Write an ffmetadata file giving each part its own chapter.

    `parts` is a list of (display_name, duration_seconds). Returns the number
    of chapters written.
    """
    lines = [";FFMETADATA1"]
    if title:
        lines.append(f"title={ffmeta_escape(title)}")
    if author:
        lines.append(f"artist={ffmeta_escape(author)}")
        lines.append(f"album_artist={ffmeta_escape(author)}")
    lines.append(f"album={ffmeta_escape(album or title)}")
    lines.append("genre=Audiobook")

    start_ms = 0
    written = 0
    for name, duration in parts:
        length_ms = int(round(max(0.0, duration) * 1000))
        if length_ms <= 0:
            continue
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start_ms}",
                  f"END={start_ms + length_ms}", f"title={ffmeta_escape(name)}"]
        start_ms += length_ms
        written += 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return written


def write_concat_list(dest: Path, paths: list) -> None:
    """Write an FFmpeg concat demuxer list file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as handle:
        for path in paths:
            escaped = Path(path).resolve().as_posix().replace("'", "'\\''")
            handle.write(f"file '{escaped}'\n")


def find_voucher(aaxc_path: Path) -> Optional[Path]:
    """Locate the sibling .voucher file for an Audible .aaxc audiobook."""
    path = Path(aaxc_path)
    for candidate in (path.with_suffix(".voucher"), Path(f"{path}.voucher")):
        if candidate.is_file():
            return candidate
    return None


def read_voucher(voucher_path: Path) -> Optional[tuple[str, str]]:
    """Read (audible_key, audible_iv) from an Audible .voucher JSON file.

    Supports both the standard `content_license.license_response.{key, iv}`
    structure produced by audible-cli / Libation and flat top-level keys.
    Returns None when the file is unreadable or missing valid 32-hex values.
    """
    try:
        data = json.loads(Path(voucher_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    lic = (data.get("content_license") or {}).get("license_response")
    if isinstance(lic, dict):
        key = str(lic.get("key") or "").strip().lower()
        iv = str(lic.get("iv") or "").strip().lower()
    else:
        key = str(data.get("key") or data.get("audible_key") or "").strip().lower()
        iv = str(data.get("iv") or data.get("audible_iv") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", key) and re.fullmatch(r"[0-9a-f]{32}", iv):
        return key, iv
    return None


def decrypt_input_args(path: Path, activation_bytes: str = "") -> tuple[list[str], str]:
    """Return (ffmpeg/ffprobe input args, error_message) for .aax or .aaxc."""
    ext = Path(path).suffix.lower()
    if ext in AAX_EXTS:
        if activation_bytes:
            return ["-activation_bytes", activation_bytes], ""
        return [], "activation bytes are not set"
    if ext in AAXC_EXTS:
        voucher = find_voucher(path)
        if voucher is None:
            return [], "no matching .voucher file beside it"
        pair = read_voucher(voucher)
        if pair is None:
            return [], f"{voucher.name} is missing a valid key/iv"
        key, iv = pair
        return ["-audible_key", key, "-audible_iv", iv], ""
    return [], ""


def probe_media(path: Path, activation_bytes: str = "") -> MediaInfo:
    """Read duration / chapter count / tags with ffprobe (never raises)."""
    info = MediaInfo()
    try:
        info.size = path.stat().st_size
    except OSError:
        pass
    if not FFPROBE:
        info.error = "ffprobe not found"
        return info

    cmd = [FFPROBE, "-v", "quiet"]
    if path.suffix.lower() in (AAX_EXTS | AAXC_EXTS):
        dec_args, _ = decrypt_input_args(path, activation_bytes)
        cmd += dec_args
    cmd += ["-print_format", "json", "-show_format", "-show_chapters", "-show_streams", str(path)]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=90, env=subprocess_env(),
                              **_no_window_kwargs())
        data = json.loads(proc.stdout or "{}")
    except Exception as exc:  # timeout, bad json, unreadable file
        info.error = f"{type(exc).__name__}: {exc}"
        return info

    fmt = data.get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    try:
        info.duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        info.duration = 0.0
    try:
        info.bitrate = int(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        info.bitrate = 0

    info.chapters = len(data.get("chapters") or [])
    info.title = tags.get("title", "") or tags.get("album", "")
    info.author = tags.get("artist", "") or tags.get("album_artist", "") or tags.get("author", "")
    info.album = tags.get("album", "")
    info.year = (tags.get("date", "") or tags.get("year", ""))[:4]

    for stream in data.get("streams") or []:
        if stream.get("codec_type") == "audio" and not info.codec:
            info.codec = stream.get("codec_name", "")
        if stream.get("codec_type") == "video":
            info.has_cover = True
    return info


# ---------------------------------------------------------------------------
# Cancellable subprocess runner with ffmpeg progress parsing
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(rb"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_PROGRESS_HINT = re.compile(rb"(^frame=|^size=|bitrate=|speed=\s*\d|Progress:\s*[=>-])")


class Cancelled(Exception):
    """Raised inside a worker thread when the user aborts the run."""


class Runner:
    """Runs external commands, streams their output, reports progress, cancels."""

    def __init__(self, log: Callable[[str, str], None], progress: Callable[[float], None]):
        self.log = log
        self.progress = progress
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.cancel_event = threading.Event()

    # -- control ----------------------------------------------------------
    def request_cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def reset(self) -> None:
        self.cancel_event.clear()

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    # -- execution --------------------------------------------------------
    def run(self, cmd: list, total: float = 0.0, echo: bool = True) -> tuple:
        """Execute cmd. Returns (returncode, captured_output). Raises Cancelled."""
        self.check_cancel()
        if echo:
            self.log(f"$ {quote_cmd(cmd)}", "cmd")

        try:
            proc = subprocess.Popen(
                [str(c) for c in cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=subprocess_env(),
                cwd=str(OUTPUT_DIR),
                **_no_window_kwargs(),
            )
        except FileNotFoundError:
            self.log(f"Executable not found: {cmd[0]}", "err")
            return 127, ""
        except Exception as exc:
            self.log(f"Could not start {cmd[0]}: {exc}", "err")
            return 126, ""

        with self._lock:
            self._proc = proc

        captured: list = []
        buf = b""
        fd = proc.stdout.fileno() if proc.stdout else None
        try:
            while fd is not None:
                try:
                    chunk = os.read(fd, 16384)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                pieces = re.split(rb"[\r\n]", buf)
                buf = pieces.pop()
                for raw in pieces:
                    if not raw.strip():
                        continue
                    self._handle_line(raw, total, captured)
            if buf.strip():
                self._handle_line(buf, total, captured)
        finally:
            try:
                proc.wait(timeout=15)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            with self._lock:
                self._proc = None

        if self.cancel_event.is_set():
            raise Cancelled()
        return proc.returncode, "\n".join(captured)

    def _handle_line(self, raw: bytes, total: float, captured: list) -> None:
        if match := _TIME_RE.search(raw):
            if total > 0:
                h, m, s = match.groups()
                done = int(h) * 3600 + int(m) * 60 + float(s)
                self.progress(max(0.0, min(1.0, done / total)))
        text = raw.decode("utf-8", "replace").strip()
        captured.append(text)
        del captured[:-400]  # keep the tail only, for error reporting
        if _PROGRESS_HINT.search(raw):
            return  # progress spam stays out of the log
        self.log(text, "tool")


class SleepGuard:
    """Keep the computer awake while a long conversion or chapter scan is running.

    On macOS this passes `-w <pid>` to caffeinate so even a hard crash releases
    the sleep assertion automatically. On Windows it uses SetThreadExecutionState
    for the same per-process lifetime.
    """

    def __init__(self, command: Optional[list[str]] = None):
        self._proc: Optional[subprocess.Popen] = None
        self._win_active = False
        self._custom_command = command

    def command(self) -> Optional[list[str]]:
        if self._custom_command is not None:
            return list(self._custom_command)
        if IS_WINDOWS:
            return None
        caffeinate = find_tool("caffeinate")
        if not caffeinate:
            return None
        return [caffeinate, "-i", "-w", str(os.getpid())]

    @property
    def active(self) -> bool:
        if self._win_active:
            return True
        return self._proc is not None and self._proc.poll() is None

    def acquire(self) -> bool:
        if self.active:
            return True
        if IS_WINDOWS and self._custom_command is None:
            try:
                import ctypes
                ES_CONTINUOUS = 0x80000000
                ES_SYSTEM_REQUIRED = 0x00000001
                ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                )
                self._win_active = True
                return True
            except Exception:
                return False
        cmd = self.command()
        if not cmd:
            return False
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                **_no_window_kwargs(),
            )
            return True
        except OSError:
            self._proc = None
            return False

    def release(self) -> None:
        if self._win_active:
            self._win_active = False
            try:
                import ctypes
                ES_CONTINUOUS = 0x80000000
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            except Exception:
                pass
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _applescript_quote(text: str) -> str:
    """Escape text for an AppleScript double-quoted string literal."""
    return str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def notification_command(title: str, message: str,
                         level: str = "ok") -> list[str]:
    """Build the osascript command for a macOS completion banner."""
    sound = "Basso" if level == "err" else "Glass"
    script = (f'display notification "{_applescript_quote(message)}" '
              f'with title "{_applescript_quote(title)}" '
              f'sound name "{sound}"')
    return ["/usr/bin/osascript", "-e", script]


def send_notification(title: str, message: str, level: str = "ok") -> bool:
    """Show a non-blocking macOS notification; silent in isolated test runs."""
    if IS_WINDOWS or os.environ.get("AAX_TOOLKIT_NO_NOTIFY") or os.environ.get("AAX_TOOLKIT_DIR"):
        return False
    cmd = notification_command(title, message, level)
    if not Path(cmd[0]).is_file():
        return False
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# In-app update check and installer
# ---------------------------------------------------------------------------

@dataclass
class ReleaseInfo:
    """A published GitHub release that the app can update itself to."""
    version: str
    tag: str
    notes: str = ""
    page_url: str = ""
    asset_name: str = ""
    download_url: str = ""
    size: int = 0


def parse_version(text: str) -> tuple[int, ...]:
    """Turn 'v1.2.3' or '1.2' into a comparable integer tuple."""
    cleaned = str(text or "").strip().lstrip("vV")
    match = re.match(r"(\d+(?:\.\d+)*)", cleaned)
    if not match:
        return ()
    parts = [int(p) for p in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer_version(candidate: str, current: str = APP_VERSION) -> bool:
    """True when `candidate` is strictly newer than `current`."""
    cand = parse_version(candidate)
    curr = parse_version(current)
    if not cand:
        return False
    if not curr:
        return True
    length = max(len(cand), len(curr))
    cand_pad = cand + (0,) * (length - len(cand))
    curr_pad = curr + (0,) * (length - len(curr))
    return cand_pad > curr_pad


def pick_release_asset(assets: list, platform: Optional[str] = None) -> Optional[dict]:
    """Choose the matching installer asset for this OS from GitHub release assets."""
    plat = platform or sys.platform
    valid = [a for a in (assets or [])
             if isinstance(a, dict) and a.get("browser_download_url")]
    if plat == "darwin":
        dmgs = [a for a in valid if str(a.get("name", "")).lower().endswith(".dmg")]
        return dmgs[0] if dmgs else None
    if plat == "win32":
        exes = [a for a in valid if str(a.get("name", "")).lower().endswith(".exe")]
        if not exes:
            return None
        setups = [a for a in exes if "setup" in str(a.get("name", "")).lower()]
        return setups[0] if setups else exes[0]
    return None


def parse_release_payload(payload: dict,
                          platform: Optional[str] = None) -> Optional[ReleaseInfo]:
    """Parse a GitHub `/releases/latest` JSON payload into a ReleaseInfo."""
    if not isinstance(payload, dict):
        return None
    if payload.get("draft") or payload.get("prerelease"):
        return None
    tag = str(payload.get("tag_name") or "").strip()
    version = tag.lstrip("vV")
    if not parse_version(version):
        return None
    asset = pick_release_asset(payload.get("assets") or [], platform=platform)
    return ReleaseInfo(
        version=version,
        tag=tag,
        notes=str(payload.get("body") or "").strip(),
        page_url=str(payload.get("html_url") or f"https://github.com/{UPDATE_REPO}/releases/latest"),
        asset_name=str(asset.get("name") or "") if asset else "",
        download_url=str(asset.get("browser_download_url") or "") if asset else "",
        size=int(asset.get("size") or 0) if asset else 0,
    )


def _system_curl() -> Optional[str]:
    """Locate the OS-bundled curl so HTTPS uses macOS Keychain / Windows Schannel.

    A PyInstaller-frozen macOS app inherits Homebrew's OpenSSL default CA path
    (/opt/homebrew/etc/openssl@3/cert.pem), which does not exist on a friend's
    Mac without Homebrew. System curl trusts the OS certificate store directly.
    """
    if IS_MACOS and Path("/usr/bin/curl").is_file():
        return "/usr/bin/curl"
    return shutil.which("curl")


def _https_get_json(url: str, timeout: float = 8.0) -> Optional[dict]:
    """Fetch JSON over HTTPS cleanly on both macOS and Windows; never raises."""
    curl = _system_curl()
    if curl:
        try:
            proc = subprocess.run(
                [curl, "-fsSL", "--max-time", str(int(max(1, timeout))),
                 "-H", f"User-Agent: AudiobookToolkit/{APP_VERSION}",
                 "-H", "Accept: application/vnd.github+json", url],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout + 3, env=subprocess_env(),
                **_no_window_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout)
        except Exception:
            pass
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"AudiobookToolkit/{APP_VERSION}",
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def fetch_latest_release(url: str = UPDATE_API_URL, timeout: float = 8.0,
                         platform: Optional[str] = None) -> Optional[ReleaseInfo]:
    """Query GitHub for the newest published release, or None if unreachable."""
    payload = _https_get_json(url, timeout=timeout)
    if not payload:
        return None
    return parse_release_payload(payload, platform=platform)


def download_update_file(url: str, destination: Path, expected_size: int = 0,
                         on_progress: Optional[Callable[[float], None]] = None,
                         should_cancel: Optional[Callable[[], bool]] = None) -> Path:
    """Download an update installer to `destination`, reporting progress.

    Writes to a `.part` file and renames only on full completion so an
    interrupted download is never mistaken for a finished installer.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    partial.unlink(missing_ok=True)
    curl = _system_curl()
    if curl:
        proc = subprocess.Popen(
            [curl, "-L", "--fail", "--silent", "--show-error",
             "-H", f"User-Agent: AudiobookToolkit/{APP_VERSION}",
             "-o", str(partial), url],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, env=subprocess_env(),
            **_no_window_kwargs(),
        )
        try:
            while proc.poll() is None:
                if should_cancel and should_cancel():
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        proc.kill()
                    partial.unlink(missing_ok=True)
                    raise Cancelled()
                if expected_size > 0 and on_progress and partial.exists():
                    try:
                        done = partial.stat().st_size
                        on_progress(min(0.99, done / expected_size))
                    except OSError:
                        pass
                time.sleep(0.15)
            err = (proc.stderr.read().decode("utf-8", "replace")
                   if proc.stderr else "").strip()
            if proc.returncode != 0 or not partial.is_file() or partial.stat().st_size < 1024:
                partial.unlink(missing_ok=True)
                raise RuntimeError(err or f"download failed (exit {proc.returncode})")
        except BaseException:
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            partial.unlink(missing_ok=True)
            raise
    else:
        req = urllib.request.Request(
            url, headers={"User-Agent": f"AudiobookToolkit/{APP_VERSION}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp, \
                    open(partial, "wb") as out:
                total = expected_size or int(resp.headers.get("Content-Length") or 0)
                done = 0
                while True:
                    if should_cancel and should_cancel():
                        raise Cancelled()
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if total > 0 and on_progress:
                        on_progress(min(0.99, done / total))
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
    if on_progress:
        on_progress(1.0)
    partial.replace(destination)
    return destination


def _macos_update_script(dmg_path: Path, bundle: Path, wait_pid: int) -> str:
    """Build the detached bash helper that swaps in a downloaded .dmg after exit."""
    return f"""#!/bin/bash
# Waits for Audiobook Toolkit to quit, replaces the .app from the downloaded
# disk image, rolls back if anything fails, and relaunches the new version.
set -u
DMG={shlex.quote(str(dmg_path))}
APP={shlex.quote(str(bundle))}
PARENT="$(dirname "$APP")"
NAME="$(basename "$APP")"
STAGED="$PARENT/.$NAME.new.$$"
BACKUP="$PARENT/.$NAME.prev.$$"
MNT="$(mktemp -d "${{TMPDIR:-/tmp}}/audiobook-update-mnt.XXXXXX")"

cleanup() {{
    hdiutil detach "$MNT" -quiet 2>/dev/null || true
    rmdir "$MNT" 2>/dev/null || true
    rm -rf "$STAGED" 2>/dev/null || true
}}
trap cleanup EXIT

while kill -0 {wait_pid} 2>/dev/null; do sleep 0.5; done
[ -f "$DMG" ] || exit 1

if ! hdiutil attach -nobrowse -readonly -quiet -mountpoint "$MNT" "$DMG"; then
    open "$DMG"
    exit 1
fi
SRC_APP="$MNT/Audiobook Toolkit.app"
if [ ! -d "$SRC_APP" ]; then
    open "$DMG"
    exit 1
fi
if ! ditto --noextattr --norsrc "$SRC_APP" "$STAGED"; then
    open "$DMG"
    exit 1
fi
xattr -dr com.apple.quarantine "$STAGED" 2>/dev/null || true

if mv "$APP" "$BACKUP" && mv "$STAGED" "$APP"; then
    rm -rf "$BACKUP" 2>/dev/null || true
    rm -f "$DMG" 2>/dev/null || true
    touch "$APP" 2>/dev/null || true
    open "$APP"
else
    [ -d "$BACKUP" ] && [ ! -d "$APP" ] && mv "$BACKUP" "$APP" 2>/dev/null || true
    open "$DMG"
    exit 1
fi
"""


def stage_macos_update(dmg_path: Path, bundle: Optional[Path] = None,
                       wait_pid: Optional[int] = None) -> tuple[bool, str]:
    """Install a downloaded macOS .dmg over the running .app once we exit.

    Falls back to opening the .dmg in Finder when running from source or from a
    read-only location (for example, launched straight out of a disk image).
    """
    target = bundle if bundle is not None else bundle_root()
    if target is None or not os.access(target.parent, os.W_OK):
        subprocess.Popen(["open", str(dmg_path)], env=subprocess_env())
        return False, "opened_dmg"
    script_dir = TEMP_DIR / "updates"
    script_dir.mkdir(parents=True, exist_ok=True)
    script = script_dir / "apply_update.sh"
    script.write_text(
        _macos_update_script(dmg_path, target, wait_pid or os.getpid()),
        encoding="utf-8",
    )
    script.chmod(0o755)
    subprocess.Popen(
        ["/bin/bash", str(script)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=subprocess_env(),
    )
    return True, "installing"


def launch_windows_update(installer_path: Path) -> tuple[bool, str]:
    """Run the downloaded Inno Setup installer silently and relaunch the app."""
    subprocess.Popen(
        [str(installer_path), "/SILENT", "/CLOSEAPPLICATIONS",
         "/RESTARTAPPLICATIONS"],
        close_fds=True,
    )
    return True, "installing"


# ---------------------------------------------------------------------------
# Cover art extraction / preview
# ---------------------------------------------------------------------------

def extract_cover(path: Path, dest: Path, runner: Optional[Runner] = None,
                  log: Optional[Callable] = None) -> Optional[Path]:
    """ffmpeg -y -i <input> -an -c:v copy -update 1 <dest>. None when no artwork."""
    if not FFMPEG:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    dec_args: list[str] = []
    if path.suffix.lower() in AAXC_EXTS:
        dec_args, _ = decrypt_input_args(path)
    cmd = [FFMPEG, "-y", *dec_args, "-i", str(path), "-an", "-c:v", "copy", "-update", "1", str(dest)]
    if runner is not None:
        code, _ = runner.run(cmd)
    else:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=120, env=subprocess_env(),
                                  **_no_window_kwargs())
            code = proc.returncode
        except Exception:
            code = 1
    if code == 0 and dest.exists() and dest.stat().st_size > 512:
        return dest
    # Some AAX files store artwork in a format stream-copy cannot write as JPEG.
    cmd = [FFMPEG, "-y", *dec_args, "-i", str(path), "-an", "-vframes", "1", "-update", "1", str(dest)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=120, env=subprocess_env(),
                              **_no_window_kwargs())
        if proc.returncode == 0 and dest.exists() and dest.stat().st_size > 512:
            return dest
    except Exception:
        pass
    if log:
        log(f"No embedded artwork found in {path.name}", "warn")
    if dest.exists():
        try:
            dest.unlink()
        except OSError:
            pass
    return None


COVER_DIR = TEMP_DIR / "covers"
#: Everything a job assembles lives here and is renamed into place only when
#: finished, so a half-written file -- or AtomicParsley's "<name>-temp-<pid>"
#: scratch copy -- never appears in the user's folder. It sits inside the output
#: folder so that final rename is on the same volume and therefore instant.
STAGING_NAME = ".audiobook-toolkit-staging"


def staging_root() -> Path:
    return OUTPUT_DIR / STAGING_NAME


def fresh_staging() -> Path:
    root = staging_root()
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    return root


def publish(staged: Path, final: Path) -> Path:
    """Move a finished file out of staging into place."""
    final.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staged), str(final))
    return final
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif")


def store_custom_cover(source_image: Path, key: Path) -> Path:
    """Normalise a chosen image to a JPEG the taggers accept, and keep it.

    Artwork gets embedded into every conversion of this file, so it is copied
    out of wherever the user picked it -- the original can move or be deleted
    without breaking the queue.
    """
    COVER_DIR.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9]+", "_", f"{key.stem}_{abs(hash(str(key))) % 10**10}")
    dest = COVER_DIR / f"{name[:80]}.jpg"
    with Image.open(source_image) as raw:
        image = raw.convert("RGB")
        if max(image.size) > 1600:          # plenty for any player
            scale = 1600 / max(image.size)
            image = image.resize((max(1, int(image.width * scale)),
                                  max(1, int(image.height * scale))), Image.LANCZOS)
        image.save(dest, "JPEG", quality=90)
    return dest


def cover_cache_path(path: Path) -> Path:
    key = re.sub(r"[^A-Za-z0-9]+", "_", f"{path.stem}_{abs(hash(str(path))) % 10**10}")
    return TEMP_DIR / f"cover_{key[:80]}.jpg"


def rounded_thumbnail(img: Image.Image, size: int, radius: int = 14) -> Image.Image:
    """Square, cropped, rounded-corner thumbnail for the preview panel."""
    img = img.convert("RGB")
    w, h = img.size
    side = min(w, h)
    img = img.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
    img = img.resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size * 4 - 1, size * 4 - 1), radius=radius * 4, fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    out = Image.new("RGB", (size, size), C_PANEL)
    out.paste(img, (0, 0), mask)
    return out


def edit_icon(size: int = 15, colour: str = C_MUTED) -> Image.Image:
    """The familiar edit mark: a pen crossing the corner of a square.

    Drawn rather than taken from a font -- there is no dependable single
    character for it, and a bare pencil reads as "draw" rather than "edit".
    """
    scale = 4
    span = size * scale
    img = Image.new("RGBA", (span, span), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    stroke = max(2, int(span * 0.085))

    # the square, drawn then opened at the top-right corner
    draw.rounded_rectangle([int(span * 0.08), int(span * 0.26),
                            int(span * 0.74), int(span * 0.92)],
                           radius=int(span * 0.12), outline=colour, width=stroke)
    draw.rectangle([int(span * 0.52), 0, span, int(span * 0.40)],
                   fill=(0, 0, 0, 0))

    # the pen, running up through that corner
    start, end = (int(span * 0.46), int(span * 0.54)), (int(span * 0.88), int(span * 0.12))
    draw.line([start, end], fill=colour, width=stroke)
    draw.polygon([(int(span * 0.36), int(span * 0.64)),
                  (int(span * 0.50), int(span * 0.58)),
                  (int(span * 0.42), int(span * 0.50))], fill=colour)
    return img.resize((size, size), Image.LANCZOS)


def placeholder_cover(size: int) -> Image.Image:
    """Generated stand-in artwork shown before anything is loaded."""
    img = Image.new("RGB", (size, size), C_PANEL2)
    draw = ImageDraw.Draw(img)
    for i in range(size):
        shade = int(28 + 16 * (i / size))
        draw.line([(0, i), (size, i)], fill=(shade, shade + 2, shade + 10))
    cx, cy = size / 2, size / 2
    bars = 9
    for i in range(bars):
        amp = (0.22 + 0.6 * abs(((i / (bars - 1)) * 2) - 1) ** 0.7) * size * 0.34
        amp = size * 0.30 - amp * 0.55
        x = cx + (i - (bars - 1) / 2) * size * 0.075
        draw.rounded_rectangle([x - size * 0.014, cy - amp, x + size * 0.014, cy + amp],
                               radius=size * 0.014, fill="#3b4354")
    img = img.filter(ImageFilter.SMOOTH)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=14, fill=255)
    out = Image.new("RGB", (size, size), C_PANEL)
    out.paste(img, (0, 0), mask)
    return out


# ---------------------------------------------------------------------------
# Queue model
# ---------------------------------------------------------------------------

@dataclass
class QueueItem:
    path: Path
    status: str = "Queued"
    detail: str = ""
    info: Optional[MediaInfo] = None
    output: Optional[Path] = None
    custom_cover: Optional[Path] = None   # replaces the embedded artwork
    row: object = field(default=None, repr=False, compare=False)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def kind(self) -> str:
        ext = self.path.suffix.lower()
        if ext in AAX_EXTS:
            return "aax"
        if ext in AAXC_EXTS:
            return "aaxc"
        if ext in MP3_EXTS:
            return "mp3"
        if ext in M4B_EXTS:
            return "m4b"
        return "other"


def register_drop(widget, handler: Callable) -> None:
    """Make one widget a drop target, ignoring widgets tkdnd cannot register."""
    try:
        widget.drop_target_register(DND_FILES)
        widget.dnd_bind("<<Drop>>", handler)
    except Exception:
        pass


def register_drop_tree(widget, handler: Callable) -> None:
    """Register a widget and every descendant, so a drop anywhere inside lands."""
    register_drop(widget, handler)
    try:
        children = widget.winfo_children()
    except Exception:
        return
    for child in children:
        register_drop_tree(child, handler)


def parse_drop_data(widget, data: str) -> list:
    """Turn a tkdnd drop payload into a list of real paths."""
    try:
        parts = widget.tk.splitlist(data)
    except Exception:
        parts = str(data).split()
    out = []
    for part in parts:
        part = str(part).strip().strip("{}")
        if part:
            out.append(Path(part))
    return out


#: Suffixes marking a download that is still in progress. Audible leaves a
#: "<name>.aax.download" *folder* next to the real file, holding a truncated
#: copy of the very audiobook being downloaded -- with the same filename. Left
#: unfiltered it gets picked up as an extra part and spliced into the book.
INCOMPLETE_SUFFIXES = (".download", ".partial", ".part", ".crdownload", ".tmp")


def is_incomplete_download(path: Path) -> bool:
    """True for in-progress download artefacts, including folder bundles."""
    if str(path.suffix).lower() in INCOMPLETE_SUFFIXES:
        return True
    for parent in list(path.parents)[:12]:
        if parent.name.lower().endswith(INCOMPLETE_SUFFIXES):
            return True
    return False


def collect_audio_files(paths: Iterable[Path], allowed: set,
                        skipped: Optional[list] = None) -> list:
    """Expand folders recursively, keep only allowed extensions, natural order.

    Anything inside an unfinished download is left out and, when `skipped` is
    given, reported so the user can be told rather than silently getting a
    half-downloaded part in the middle of their audiobook.
    """
    found: list = []
    for path in paths:
        try:
            if path.is_dir():
                nested = []
                for candidate in path.rglob("*"):
                    if (not candidate.is_file()
                            or candidate.suffix.lower() not in allowed):
                        continue
                    try:
                        relative = candidate.relative_to(path).parts
                    except ValueError:
                        relative = (candidate.name,)
                    # skips dotfiles and anything in a hidden folder, which is
                    # how the staging folder stays out of its own scans
                    if any(part.startswith(".") for part in relative):
                        continue
                    if is_incomplete_download(candidate):
                        if skipped is not None:
                            skipped.append(candidate)
                        continue
                    nested.append(candidate)
                found.extend(sorted(nested, key=lambda p: natural_key(p.name)))
            elif path.is_file() and path.suffix.lower() in allowed:
                if is_incomplete_download(path):
                    if skipped is not None:
                        skipped.append(path)
                    continue
                found.append(path)
        except OSError:
            continue
    seen, unique = set(), []
    for path in found:
        resolved = str(path.resolve())
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


# ---------------------------------------------------------------------------
# Queue widgets
# ---------------------------------------------------------------------------

class QueueRow(ctk.CTkFrame):
    """One file in the queue: index, name, details, status and row actions."""

    def __init__(self, master, panel: "QueuePanel", item: QueueItem, index: int):
        super().__init__(master, fg_color=C_PANEL2, corner_radius=8, height=52)
        self.panel = panel
        self.item = item
        self.selected = False

        self.grid_columnconfigure(1, weight=1)

        self.idx_label = ctk.CTkLabel(self, text=f"{index:02d}", width=30,
                                      font=ctk.CTkFont(size=11, weight="bold"),
                                      text_color=C_MUTED)
        self.idx_label.grid(row=0, column=0, rowspan=2, padx=(10, 4), pady=8)

        self.name_label = ctk.CTkLabel(self, text=elide(item.name, 54), anchor="w",
                                       font=ctk.CTkFont(size=12, weight="bold"),
                                       text_color=C_TEXT)
        self.name_label.grid(row=0, column=1, sticky="ew", padx=4, pady=(7, 0))

        self.detail_label = ctk.CTkLabel(self, text="reading…", anchor="w",
                                         font=ctk.CTkFont(size=10), text_color=C_MUTED)
        self.detail_label.grid(row=1, column=1, sticky="ew", padx=4, pady=(0, 7))

        self.status_label = ctk.CTkLabel(self, text=item.status, width=86, anchor="e",
                                         font=ctk.CTkFont(size=11, weight="bold"),
                                         text_color=STATUS_COLORS.get(item.status, C_MUTED))
        self.status_label.grid(row=0, column=2, rowspan=2, padx=6)

        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.grid(row=0, column=3, rowspan=2, padx=(0, 8))
        if panel.show_order:
            self._mini_button(actions, "▲", lambda: panel.move(item, -1)).pack(side="left", padx=1)
            self._mini_button(actions, "▼", lambda: panel.move(item, 1)).pack(side="left", padx=1)
        self._mini_button(actions, "✕", lambda: panel.remove(item),
                          hover=C_ERR).pack(side="left", padx=(4, 0))

        for widget in (self, self.idx_label, self.name_label, self.detail_label):
            widget.bind("<Button-1>", lambda _e: panel.select(item))
        self.refresh()

    @staticmethod
    def _mini_button(master, text: str, command: Callable, hover: str = C_PANEL3):
        return ctk.CTkButton(master, text=text, width=24, height=24, corner_radius=6,
                             fg_color=C_PANEL3, hover_color=hover, text_color=C_TEXT,
                             font=ctk.CTkFont(size=11), command=command)

    def refresh(self) -> None:
        item = self.item
        self.status_label.configure(text=item.status,
                                    text_color=STATUS_COLORS.get(item.status, C_MUTED))
        if item.detail:
            detail = item.detail
        elif item.info is not None:
            info = item.info
            bits = [item.path.suffix.lower().lstrip("."), human_size(info.size)]
            if info.duration:
                bits.append(human_duration(info.duration))
            if info.chapters:
                bits.append(f"{info.chapters} chapters")
            if info.codec:
                bits.append(info.codec)
            detail = "  ·  ".join(bits)
        else:
            detail = "reading…"
        self.detail_label.configure(text=elide(detail, 70))

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.configure(fg_color=C_PANEL3 if selected else C_PANEL2,
                       border_width=1 if selected else 0,
                       border_color=C_ACCENT if selected else C_PANEL2)
        self.idx_label.configure(text_color=C_ACCENT if selected else C_MUTED)


class QueuePanel(ctk.CTkFrame):
    """Scrollable, interactive list of queued files."""

    def __init__(self, master, title: str, allowed: set, on_select: Callable,
                 on_change: Optional[Callable] = None, show_order: bool = False,
                 empty_hint: str = "Nothing queued yet."):
        super().__init__(master, fg_color=C_PANEL, corner_radius=12)
        self.allowed = allowed
        self.on_select_cb = on_select
        self.on_change_cb = on_change
        self.show_order = show_order
        self.empty_hint = empty_hint
        self.items: list = []
        self.selected: Optional[QueueItem] = None
        self._drop_handler: Optional[Callable] = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        header.grid_columnconfigure(1, weight=1)
        self.title_label = ctk.CTkLabel(header, text=title,
                                        font=ctk.CTkFont(size=12, weight="bold"),
                                        text_color=C_TEXT)
        self.title_label.grid(row=0, column=0, sticky="w")

        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent",
                                             scrollbar_button_color=C_PANEL3,
                                             scrollbar_button_hover_color=C_ACCENT)
        self.scroll.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 10))
        self.scroll.grid_columnconfigure(0, weight=1)

        self.empty_label = ctk.CTkLabel(self.scroll, text=self.empty_hint,
                                        font=ctk.CTkFont(size=11), text_color=C_MUTED)
        self.empty_label.grid(row=0, column=0, pady=24)

        # count on the left, list actions on the right, on one line
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 10))
        footer.grid_columnconfigure(1, weight=1)
        self.count_label = ctk.CTkLabel(footer, text="0 items", anchor="w",
                                        font=ctk.CTkFont(size=11), text_color=C_MUTED)
        self.count_label.grid(row=0, column=0, sticky="w")
        self.actions = ctk.CTkFrame(footer, fg_color="transparent")
        self.actions.grid(row=0, column=2, sticky="e")

    def add_list_button(self, text: str, command: Callable, width: int = 68):
        """Add a button to the footer beside the item count."""
        button = ctk.CTkButton(self.actions, text=text, width=width, height=28,
                               corner_radius=8, fg_color=C_PANEL2,
                               hover_color=C_PANEL3, text_color=C_MUTED,
                               font=ctk.CTkFont(size=11), command=command)
        button.pack(side="left", padx=(6, 0))
        return button

    # -- drop support -----------------------------------------------------
    def enable_drop(self, handler: Callable) -> None:
        self._drop_handler = handler
        register_drop_tree(self, handler)

    def _register_new_widgets(self) -> None:
        if self._drop_handler:
            register_drop_tree(self, self._drop_handler)

    # -- mutation ---------------------------------------------------------
    def add_paths(self, paths: Iterable[Path]) -> tuple:
        """Expand folders and add what fits. Scans on the calling thread."""
        return self.add_files(collect_audio_files(paths, self.allowed))

    def add_files(self, files: Iterable[Path]) -> tuple:
        """Add already-collected files."""
        files = list(files)
        existing = {str(i.path.resolve()) for i in self.items}
        added = []
        for path in files:
            if str(path.resolve()) in existing:
                continue
            item = QueueItem(path=path)
            self.items.append(item)
            added.append(item)
        rejected = len(files) - len(added)
        if added:
            self.rebuild()
            if self.selected is None:
                self.select(added[0])
        return added, rejected

    def remove(self, item: QueueItem) -> None:
        if item in self.items:
            self.items.remove(item)
        if self.selected is item:
            self.selected = None
        self.rebuild()
        if self.items and self.selected is None:
            self.select(self.items[0])
        elif not self.items:
            self.on_select_cb(None)

    def clear(self) -> None:
        self.items.clear()
        self.selected = None
        self.rebuild()
        self.on_select_cb(None)

    def move(self, item: QueueItem, delta: int) -> None:
        if item not in self.items:
            return
        index = self.items.index(item)
        target = index + delta
        if 0 <= target < len(self.items):
            self.items[index], self.items[target] = self.items[target], self.items[index]
            self.rebuild()

    def sort_natural(self) -> None:
        self.items.sort(key=lambda i: natural_key(i.path.name))
        self.rebuild()

    def select(self, item: Optional[QueueItem]) -> None:
        self.selected = item
        for existing in self.items:
            if isinstance(existing.row, QueueRow):
                existing.row.set_selected(existing is item)
        self.on_select_cb(item)

    # -- rendering --------------------------------------------------------
    def rebuild(self) -> None:
        for child in self.scroll.winfo_children():
            child.destroy()
        if not self.items:
            self.empty_label = ctk.CTkLabel(self.scroll, text=self.empty_hint,
                                            font=ctk.CTkFont(size=11), text_color=C_MUTED)
            self.empty_label.grid(row=0, column=0, pady=24)
        for index, item in enumerate(self.items, start=1):
            row = QueueRow(self.scroll, self, item, index)
            row.grid(row=index - 1, column=0, sticky="ew", pady=3, padx=2)
            item.row = row
            row.set_selected(item is self.selected)
        self.count_label.configure(text=f"{len(self.items)} item" +
                                   ("" if len(self.items) == 1 else "s"))
        self._register_new_widgets()
        if self.on_change_cb:
            self.on_change_cb()

    def update_item(self, item: QueueItem, status: Optional[str] = None,
                    detail: Optional[str] = None) -> None:
        if status is not None:
            item.status = status
        if detail is not None:
            item.detail = detail
        if isinstance(item.row, QueueRow):
            try:
                item.row.refresh()
            except Exception:
                pass

    def reset_statuses(self) -> None:
        for item in self.items:
            if item.status in ("Done", "Failed", "Skipped", "Cancelled"):
                item.status = "Queued"
                item.detail = ""
            self.update_item(item)


class DropZone(ctk.CTkFrame):
    """Landing target for files, multi-part sets and folders.

    The whole box is the target, including the text and the buttons: every
    descendant is registered with tkdnd, and each drag handler returns the
    proposed action. Returning nothing from a <<DropEnter>> handler reads as
    "refuse", which is what previously made the label and buttons behave like
    holes in the target.
    """

    ACTIONS = ("copy", "move", "link", "ask", "private")

    def __init__(self, master, text: str, subtext: str, on_files: Callable,
                 on_browse: Callable, on_browse_folder: Callable):
        super().__init__(master, fg_color=C_PANEL, corner_radius=14,
                         border_width=2, border_color=C_BORDER)
        self.on_files = on_files
        self.active = False
        self._idle_text = text
        self._idle_subtext = subtext
        self._disarm_job = None
        self.grid_columnconfigure(0, weight=1)

        self.icon = ctk.CTkLabel(self, text="⤓", font=ctk.CTkFont(size=34),
                                 text_color=C_ACCENT)
        self.icon.grid(row=0, column=0, pady=(18, 0))
        self.title_label = ctk.CTkLabel(self, text=text,
                                        font=ctk.CTkFont(size=14, weight="bold"),
                                        text_color=C_TEXT)
        self.title_label.grid(row=1, column=0, pady=(4, 0))
        self.sub_label = ctk.CTkLabel(self, text=subtext, font=ctk.CTkFont(size=11),
                                      text_color=C_MUTED)
        self.sub_label.grid(row=2, column=0, pady=(2, 10))

        self.buttons = ctk.CTkFrame(self, fg_color="transparent")
        self.buttons.grid(row=3, column=0, pady=(0, 18))
        self.browse_button = ctk.CTkButton(
            self.buttons, text="Select files", width=124, height=32, corner_radius=8,
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER, text_color="#ffffff",
            font=ctk.CTkFont(size=12, weight="bold"), command=on_browse)
        self.browse_button.pack(side="left", padx=4)
        self.folder_button = ctk.CTkButton(
            self.buttons, text="Select folder", width=124, height=32, corner_radius=8,
            fg_color=C_PANEL3, hover_color=C_BORDER, text_color=C_TEXT,
            font=ctk.CTkFont(size=12), command=on_browse_folder)
        self.folder_button.pack(side="left", padx=4)

    # -- appearance -------------------------------------------------------
    def highlight(self, active: bool) -> None:
        """Make it unmistakable that the pointer is over the target."""
        if active == self.active:
            return
        self.active = active
        if active:
            self.configure(border_width=3, border_color=C_ACCENT,
                           fg_color=C_DROP_ACTIVE)
            self.icon.configure(text="⇩", text_color=C_ACCENT_HOVER)
            self.title_label.configure(text="Release to add these files",
                                       text_color=C_ACCENT_HOVER)
            self.sub_label.configure(text="anywhere in this box works",
                                     text_color=C_ACCENT)
        else:
            self.configure(border_width=2, border_color=C_BORDER, fg_color=C_PANEL)
            self.icon.configure(text="⤓", text_color=C_ACCENT)
            self.title_label.configure(text=self._idle_text, text_color=C_TEXT)
            self.sub_label.configure(text=self._idle_subtext, text_color=C_MUTED)

    # -- drag tracking ----------------------------------------------------
    def _action_of(self, event) -> str:
        action = getattr(event, "action", None)
        return action if action in self.ACTIONS else "copy"

    def arm(self, event=None):
        """Pointer entered (or is moving inside) the box."""
        if self._disarm_job is not None:
            try:
                self.after_cancel(self._disarm_job)
            except Exception:
                pass
            self._disarm_job = None
        self.highlight(True)
        return self._action_of(event)

    def disarm(self, event=None):
        """Pointer left a widget -- wait a moment before dropping the highlight.

        Moving between the box and a widget inside it fires a leave and an
        enter in no guaranteed order, so a short delay stops the highlight
        flickering off as the pointer crosses the text or the buttons.
        """
        if self._disarm_job is not None:
            try:
                self.after_cancel(self._disarm_job)
            except Exception:
                pass
        self._disarm_job = self.after(90, lambda: self.highlight(False))
        return self._action_of(event)

    def destroy(self) -> None:
        """Drop the un-highlight timer, which fires 90ms after a pointer
        leaves -- long enough for the window to have closed underneath it."""
        if self._disarm_job is not None:
            try:
                self.after_cancel(self._disarm_job)
            except Exception:
                pass
            self._disarm_job = None
        super().destroy()

    def enable_drop(self, handler: Callable) -> None:
        """Register every widget in the box, visuals included."""
        def on_drop(event):
            if self._disarm_job is not None:
                try:
                    self.after_cancel(self._disarm_job)
                except Exception:
                    pass
                self._disarm_job = None
            self.highlight(False)
            return handler(event)

        self.drop_handler = on_drop
        for widget in self.every_widget():
            register_drop(widget, on_drop)
            for sequence, callback in (("<<DropEnter>>", self.arm),
                                       ("<<DropPosition>>", self.arm),
                                       ("<<DropLeave>>", self.disarm)):
                try:
                    widget.dnd_bind(sequence, callback)
                except Exception:
                    pass

    def every_widget(self) -> list:
        """This box and everything inside it."""
        found = [self]
        index = 0
        while index < len(found):
            try:
                found.extend(found[index].winfo_children())
            except Exception:
                pass
            index += 1
        return found


def scroll_canvas_pixels(canvas, pixels: int) -> None:
    """Move a canvas view by a pixel amount.

    A canvas yview only understands "units" and "pages", so the pixel delta a
    trackpad reports has to be converted into a fraction of the scrollregion.
    """
    try:
        first, last = canvas.yview()
    except Exception:
        return
    if (first, last) == (0.0, 1.0):
        return                              # nothing to scroll
    total = 0.0
    try:
        region = str(canvas.cget("scrollregion") or "").split()
        if len(region) == 4:
            total = float(region[3]) - float(region[1])
    except Exception:
        total = 0.0
    if total <= 0:
        try:
            box = canvas.bbox("all")
            total = float(box[3] - box[1]) if box else 0.0
        except Exception:
            return
    if total <= 0:
        return
    span = last - first
    target = min(max(first + pixels / total, 0.0), max(0.0, 1.0 - span))
    canvas.yview_moveto(target)


class ScrollRouter:
    """Make two-finger trackpad scrolling work in every scrollable area.

    Tk 9 reports precise trackpad scrolling as a <TouchpadScroll> event, which
    is separate from the <MouseWheel> event a wheel produces. Tk's own Text
    bindings handle it, but the Canvas class has no binding for it at all, and
    CustomTkinter -- written against Tk 8.6 -- only listens for <MouseWheel>.
    Its scrollable frames are canvases, so on a trackpad nothing moved and the
    scrollbar had to be dragged by hand.

    This listens once, application-wide, and forwards the scroll to whatever
    scrollable thing sits under the pointer.
    """

    #: widgets Tk already scrolls by itself -- forwarding would double the speed
    SELF_SCROLLING = (tkinter.Text, ctk.CTkTextbox, ctk.CTkScrollbar)

    def __init__(self, root):
        self.root = root
        self.available = False
        try:
            # unknown to Tk 8.6, where a wheel event is all there is
            root.bind_all("<TouchpadScroll>", self.on_touchpad_scroll, add=True)
            self.available = True
        except Exception:
            pass

    def _resolve(self, raw):
        if isinstance(raw, str):
            try:
                return self.root.nametowidget(raw)
            except Exception:
                return None
        return raw

    def canvas_under(self, widget):
        """The scrollable canvas owning `widget`, or None."""
        node = widget
        for _ in range(30):
            if node is None:
                return None
            if isinstance(node, self.SELF_SCROLLING):
                return None
            if isinstance(node, ctk.CTkScrollableFrame):
                return getattr(node, "_parent_canvas", None)
            # the empty space below the last row is the canvas itself; a
            # scrollregion is what distinguishes it from the canvases
            # CustomTkinter uses to draw buttons and frames
            if isinstance(node, tkinter.Canvas):
                try:
                    if str(node.cget("scrollregion") or "").strip():
                        return node
                except Exception:
                    pass
            node = getattr(node, "master", None)
        return None

    def on_touchpad_scroll(self, event):
        canvas = self.canvas_under(self._resolve(getattr(event, "widget", None)))
        if canvas is None:
            return
        try:
            # Tk packs both axes into one integer; this is the documented unpacker
            _delta_x, delta_y = self.root.tk.call("tk::PreciseScrollDeltas",
                                                  event.delta)
            step = int(self.root.tk.call("tk::ScaleNum", -int(delta_y)))
        except Exception:
            return
        if step:
            scroll_canvas_pixels(canvas, step)


def bind_click_tree(widget, handler: Callable) -> None:
    """Bind a click on a widget and everything drawn inside it, to any depth.

    CustomTkinter widgets are little trees of canvases and labels, so a click
    lands on some child rather than the wrapper -- including on the padding,
    which belongs to the frame's own canvas.
    """
    pending = [widget]
    while pending:
        target = pending.pop()
        try:
            target.bind("<Button-1>", handler)
        except Exception:
            pass
        try:
            target.configure(cursor=HAND_CURSOR)
        except Exception:
            pass
        try:
            pending.extend(target.winfo_children())
        except Exception:
            pass


class InlineEdit(ctk.CTkFrame):
    """A value shown as plain text until its edit mark is clicked.

    Locked, it is a label -- no field to type into by accident, and no entry
    padding pushing the text away from the mark. The mark itself becomes the
    revert control while editing, which keeps the row to two widgets.
    """

    GAP = 4        # px between the mark and the text it edits

    def __init__(self, master, variable, font, placeholder: str = "",
                 validator: Optional[Callable] = None,
                 on_state_change: Optional[Callable] = None,
                 accent_text: bool = False, entry_width: Optional[int] = None,
                 save_below: bool = False, on_save: Optional[Callable] = None):
        super().__init__(master, fg_color="transparent")
        self.variable = variable
        self.placeholder = placeholder
        self.validator = validator
        self.on_state_change = on_state_change
        #: resolved on every refresh, so it tracks the current theme
        self.accent_text = accent_text
        self.save_below = save_below
        self.on_save = on_save
        self.editing = False
        self._backup = ""
        self.grid_columnconfigure(1, weight=1)

        self._edit_image = ctk.CTkImage(light_image=edit_icon(15, C_MUTED),
                                        dark_image=edit_icon(15, C_MUTED),
                                        size=(15, 15))
        self.icon_button = ctk.CTkButton(
            self, text="", image=self._edit_image, width=26, height=26,
            corner_radius=7, fg_color="transparent", hover_color=C_PANEL2,
            text_color=C_WARN, font=ctk.CTkFont(size=15, weight="bold"),
            command=self.toggle)
        self.icon_button.grid(row=0, column=0, padx=(0, self.GAP))

        self.value_label = ctk.CTkLabel(self, text="", anchor="w", justify="left",
                                        font=font,
                                        text_color=C_ACCENT if accent_text else C_TEXT)
        self.entry = ctk.CTkEntry(self, textvariable=variable, height=28,
                                  corner_radius=7, fg_color=C_BG,
                                  border_width=2, border_color=C_ACCENT,
                                  text_color=C_TEXT, font=font,
                                  placeholder_text=placeholder,
                                  **({"width": entry_width} if entry_width else {}))
        self.entry.bind("<Return>", lambda _e: self.commit())
        self.entry.bind("<Escape>", lambda _e: self.revert())
        # The text itself opens the editor too. The mark is the affordance, but
        # reaching for the words you want to change is the natural thing to do.
        # Save and revert stay on their buttons, so nothing is committed by a
        # stray click.
        bind_click_tree(self.value_label, lambda _e=None: self.begin_edit())
        # Its own Save, right under the field it belongs to -- one shared
        # button further down reads as belonging to whatever is below it.
        self.save_button = ctk.CTkButton(
            self, text="Save", height=26, corner_radius=7, fg_color=C_ACCENT,
            hover_color=C_ACCENT_HOVER, text_color="#ffffff",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: (self.on_save or self.commit)()
            if self.on_save is None else self.on_save(self))

        self._trace = None
        self.bind_variable(variable, placeholder)

    def bind_variable(self, variable, placeholder: str = "") -> None:
        """Point the field at another value, e.g. when the tab changes."""
        if self._trace is not None:
            try:
                self.variable.trace_remove("write", self._trace)
            except Exception:
                pass
        self.variable = variable
        self.placeholder = placeholder
        self.entry.configure(textvariable=variable, placeholder_text=placeholder)
        self._trace = variable.trace_add("write", lambda *_: self._refresh_label())
        self._show_label()

    # -- display ---------------------------------------------------------
    def _refresh_label(self) -> None:
        value = self.variable.get().strip()
        filled = C_ACCENT if self.accent_text else C_TEXT
        self.value_label.configure(text=value or self.placeholder,
                                   text_color=filled if value else C_MUTED)

    def _show_label(self) -> None:
        self.entry.grid_remove()
        self.save_button.grid_remove()
        self._refresh_label()
        self.value_label.grid(row=0, column=1, sticky="ew")
        self.icon_button.configure(image=self._edit_image, text="",
                                   hover_color=C_PANEL2)

    def _show_entry(self) -> None:
        self.value_label.grid_remove()
        self.entry.grid(row=0, column=1, sticky="ew")
        # the mark becomes the revert control while the field is open
        self.icon_button.configure(image=None, text="↺", hover_color=C_PANEL3)
        if self.save_below:
            self.save_button.grid(row=1, column=1, sticky="ew", pady=(5, 1))
        self.entry.focus_set()
        try:
            self.entry.select_range(0, "end")
        except Exception:
            pass

    def rebuild_icon(self) -> None:
        """Redraw the mark after a theme change."""
        self._edit_image.configure(light_image=edit_icon(15, C_MUTED),
                                    dark_image=edit_icon(15, C_MUTED))

    # -- state -----------------------------------------------------------
    def toggle(self) -> None:
        self.revert() if self.editing else self.begin_edit()

    def begin_edit(self) -> None:
        self._backup = self.variable.get()
        self.editing = True
        self._show_entry()
        if self.on_state_change:
            self.on_state_change(self, True)

    def commit(self) -> bool:
        """Accept what was typed. Returns False if a validator refused it."""
        if not self.editing:
            return True
        if self.validator is not None:
            problem = self.validator(self.variable.get())
            if problem:
                self.entry.focus_set()
                return False
        self.editing = False
        self._show_label()
        if self.on_state_change:
            self.on_state_change(self, False)
        return True

    def revert(self) -> None:
        self.variable.set(self._backup)
        self.editing = False
        self._show_label()
        if self.on_state_change:
            self.on_state_change(self, False)


class ThemePicker(ctk.CTkFrame):
    """A colour square and a chevron in one control, with a previewing list.

    CTkOptionMenu draws its list as a plain text menu, so it cannot show a
    swatch beside each name -- which is the point here, since the names alone
    do not tell you what the colour looks like. Hence the small popup.
    """

    def __init__(self, master, current: str, on_pick: Callable):
        # no fixed width: the frame hugs its contents, so the padding either
        # side of them stays even
        super().__init__(master, fg_color=C_PANEL2, corner_radius=8,
                         border_width=1, border_color=C_BORDER)
        self.on_pick = on_pick
        self.current = current
        self.popup: Optional[tkinter.Toplevel] = None
        self.rows: dict = {}
        self._dismiss_binding = None
        self._escape_binding = None
        self._follow_binding = None

        self.swatch = ctk.CTkFrame(self, width=20, height=20, corner_radius=5,
                                   fg_color=THEMES[current][0])
        self.swatch.grid(row=0, column=0, padx=(7, 5), pady=4)
        self.swatch.grid_propagate(False)
        # subdued, like the status log's chevron -- no accent around it
        self.chevron = ctk.CTkLabel(self, text="▼", width=12,
                                    font=ctk.CTkFont(size=10, weight="bold"),
                                    text_color=C_MUTED)
        self.chevron.grid(row=0, column=1, padx=(0, 7))
        bind_click_tree(self, lambda _e: self.toggle())

    def set_current(self, name: str) -> None:
        self.current = name
        self.swatch.configure(fg_color=THEMES[name][0])

    def toggle(self) -> None:
        self.close() if self.popup is not None else self.open()

    def close(self) -> None:
        root = self.winfo_toplevel()
        for attribute, sequence in (("_dismiss_binding", "<Button-1>"),
                                    ("_escape_binding", "<Escape>"),
                                    ("_follow_binding", "<Configure>")):
            binding = getattr(self, attribute, None)
            if binding is not None:
                try:
                    root.unbind(sequence, binding)
                except Exception:
                    pass
                setattr(self, attribute, None)
        if self.popup is not None:
            try:
                self.popup.destroy()
            except Exception:
                pass
            self.popup = None
            self.rows = {}

    def _dismiss_if_outside(self, event) -> None:
        """Close on a click anywhere in the main window but the control.

        A click on the list itself never arrives here: it is a window of its
        own, and this is bound to the main one.
        """
        if self.popup is None:
            return
        target = str(getattr(event, "widget", ""))
        mine = str(self)
        if not (target == mine or target.startswith(mine + ".")):
            self.close()

    def open(self) -> None:
        """Show the list on a small window of its own, under the control.

        It used to be a frame placed over the main window. Widgets in one
        window share a drawing surface on macOS, so the tab buttons this hangs
        over painted through the list as soon as the pointer touched them --
        the same thing that made the status log look like it would not close.
        """
        self.close()
        root = self.winfo_toplevel()
        window = self.popup = tkinter.Toplevel(root)
        window.withdraw()
        window.overrideredirect(True)
        window.transient(root)
        window.configure(bg=C_BORDER)
        window.bind("<Escape>", lambda _e: self.close())
        panel = ctk.CTkFrame(window, fg_color=C_PANEL2, corner_radius=8,
                             border_width=1, border_color=C_BORDER)
        panel.pack(fill="both", expand=True)
        panel.grid_columnconfigure(0, weight=1)

        last = len(THEMES) - 1
        for index, (name, colours) in enumerate(THEMES.items()):
            row = ctk.CTkFrame(panel, fg_color=C_PANEL3 if name == self.current
                               else "transparent", corner_radius=6)
            row.grid(row=index, column=0, sticky="ew", padx=8,
                     pady=(8 if index == 0 else 0, 8 if index == last else 4))
            row.grid_columnconfigure(1, weight=1)
            swatch = ctk.CTkFrame(row, width=16, height=16, corner_radius=4,
                                  fg_color=colours[0])
            swatch.grid(row=0, column=0, padx=(10, 9), pady=6)
            swatch.grid_propagate(False)
            label = ctk.CTkLabel(row, text=name, anchor="w",
                                 font=ctk.CTkFont(size=12), text_color=C_TEXT)
            label.grid(row=0, column=1, sticky="ew", padx=(0, 16))
            bind_click_tree(row, lambda _e, n=name: self.pick(n))
            for widget in (row, swatch, label):
                widget.bind("<Enter>", lambda _e, r=row: r.configure(fg_color=C_PANEL3))
                widget.bind("<Leave>", lambda _e, r=row, n=name: r.configure(
                    fg_color=C_PANEL3 if n == self.current else "transparent"))
            self.rows[name] = row

        root.update_idletasks()
        self._place(panel)
        window.deiconify()
        window.lift()

        self._dismiss_binding = root.bind("<Button-1>", self._dismiss_if_outside,
                                          add="+")
        self._escape_binding = root.bind("<Escape>", lambda _e: self.close(),
                                         add="+")
        self._follow_binding = root.bind("<Configure>", self._follow, add="+")

    def _place(self, panel) -> None:
        """Hang the list under the control, never off the window edge."""
        root = self.winfo_toplevel()
        width = panel.winfo_reqwidth()
        height = panel.winfo_reqheight()
        x = max(root.winfo_rootx() + 8,
                min(self.winfo_rootx() + self.winfo_width() - width,
                    root.winfo_rootx() + root.winfo_width() - width - 8))
        y = self.winfo_rooty() + self.winfo_height() + 6
        self.popup.geometry(f"{width}x{height}+{int(x)}+{int(y)}")

    def _follow(self, event) -> None:
        try:
            if (self.popup is not None
                    and getattr(event, "widget", None) is self.winfo_toplevel()):
                self._place(self.popup.winfo_children()[0])
        except (tkinter.TclError, IndexError):
            pass

    def pick(self, name: str) -> None:
        self.close()
        self.set_current(name)
        self.on_pick(name)


class TabBar(ctk.CTkFrame):
    """Tab selector on its own row, with the page below it.

    CTkTabview draws its buttons overlapping the top edge of the page, which
    leaves the controls underneath looking cramped. This keeps the selector and
    the page in separate grid rows with real space between them.
    """

    def __init__(self, master, names: list, on_change: Optional[Callable] = None):
        super().__init__(master, fg_color="transparent")
        self.on_change = on_change
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._names = list(names)
        self._current: Optional[str] = None

        self._var = ctk.StringVar(value=self._names[0])
        self.selector = ctk.CTkSegmentedButton(
            self, values=self._names, variable=self._var, command=self.set,
            height=38, corner_radius=10, fg_color=C_PANEL,
            selected_color=C_ACCENT, selected_hover_color=C_ACCENT_HOVER,
            unselected_color=C_PANEL, unselected_hover_color=C_PANEL3,
            text_color=C_TEXT, font=ctk.CTkFont(size=13, weight="bold"))
        self.selector.grid(row=0, column=0, sticky="ew", pady=(0, 12))

        # Transparent: each thing on a tab (the activation card, the drop box,
        # the queue) is its own card sitting on the window background. A panel
        # colour here would make them all look like one nested container.
        self._pages = {}
        for name in self._names:
            self._pages[name] = ctk.CTkFrame(self, fg_color="transparent")
        self.set(self._names[0])

    @property
    def names(self) -> list:
        return list(self._names)

    def page(self, name: str) -> ctk.CTkFrame:
        return self._pages[name]

    def get(self) -> str:
        return self._var.get()

    def set(self, name: str) -> None:
        if name not in self._pages:
            raise ValueError(f"TabBar has no tab named {name!r}")
        if name == self._current:
            return
        if self._current is not None:
            self._pages[self._current].grid_remove()
        self._pages[name].grid(row=1, column=0, sticky="nsew")
        self._current = name
        if self._var.get() != name:
            self._var.set(name)
        if self.on_change:
            self.on_change(name)


class CoverPanel(ctk.CTkFrame):
    """Right-hand sidebar: artwork preview plus the selected book's metadata."""

    SIZE = 236          # artwork is generated at this size
    MIN_SIZE = 92       # ...and shown smaller when the window is short
    SCROLL_MIN = 48     # smallest useful height for the scrolling details
    #: Fixed, so the panel does not resize as its per-tab controls change --
    #: wide enough for the widest of them (the MP3 quality dropdown).
    WIDTH = 352

    def __init__(self, master, on_open_output: Callable, on_change_output: Callable,
                 on_change_cover: Callable, on_revert_cover: Callable,
                 on_field_edit: Callable, on_save_field: Callable):
        super().__init__(master, fg_color=C_PANEL, corner_radius=12,
                         width=self.WIDTH)
        # stops the tab-specific controls from driving the panel's width
        self.grid_propagate(False)
        self.grid_columnconfigure(0, weight=1)
        self._placeholder = ctk.CTkImage(light_image=placeholder_cover(self.SIZE),
                                         dark_image=placeholder_cover(self.SIZE),
                                         size=(self.SIZE, self.SIZE))
        self._current_key: Optional[str] = None
        self._cover_ref: Optional[ctk.CTkImage] = None
        self._cover_size = self.SIZE

        # -- sticky top: artwork, title, author ---------------------------
        self.caption_label = ctk.CTkLabel(
            self, text="COVER PREVIEW", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=C_MUTED)
        self.caption_label.grid(row=0, column=0, sticky="w", padx=16, pady=(14, 6))

        # The artwork edits itself: hovering it reveals the change control,
        # the way a profile picture does. Revert only appears once there is
        # something to revert.
        self.cover_holder = ctk.CTkFrame(self, fg_color="transparent")
        self.cover_holder.grid(row=1, column=0, padx=16, pady=(0, 6))
        self.cover_label = ctk.CTkLabel(self.cover_holder, text="",
                                        image=self._placeholder)
        self.cover_label.grid(row=0, column=0)
        self.cover_overlay = ctk.CTkButton(
            self.cover_holder, text="✎   Change Cover", height=30,
            corner_radius=0, fg_color=C_PANEL3, hover_color=C_ACCENT,
            text_color=C_TEXT, font=ctk.CTkFont(size=11, weight="bold"),
            command=on_change_cover)
        self.change_cover_button = self.cover_overlay      # alias
        self._cover_hover_job = None
        # An empty cover is a drop target, and says so. Once artwork is there,
        # changing it is a deliberate click on the overlay instead.
        self.cover_hint = ctk.CTkLabel(
            self.cover_holder, text="drop an image here",
            font=ctk.CTkFont(size=10), text_color=C_MUTED,
            fg_color=C_PANEL2, corner_radius=6)
        # the cover starts empty, so the hint starts visible
        self.cover_hint.place(relx=0.5, rely=0.86, anchor="center")
        self._cover_enabled = False
        # The hint sits where the hover overlay appears, so without these it
        # would swallow the very interaction it is advertising.
        for widget in (self.cover_label, self.cover_overlay, self.cover_hint):
            widget.bind("<Enter>", self._cover_enter)
            widget.bind("<Leave>", self._cover_leave)
        bind_click_tree(self.cover_hint, lambda _e: on_change_cover())

        self.revert_cover_button = ctk.CTkButton(
            self, text="↺   Revert cover", height=26, corner_radius=7,
            fg_color=C_PANEL2, hover_color=C_PANEL3, text_color=C_WARN,
            font=ctk.CTkFont(size=10, weight="bold"), command=on_revert_cover)

        # Title and author: what gets written into the finished book. Shown as
        # plain text with an edit mark, so neither can be nudged by accident.
        self.title_caption = ctk.CTkLabel(
            self, text="TITLE", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=C_MUTED)
        self.title_caption.grid(row=3, column=0, sticky="w", padx=16)

        self.title_field = InlineEdit(
            self, ctk.StringVar(value=""),
            ctk.CTkFont(size=14, weight="bold"),
            placeholder="auto — from the files' tags",
            on_state_change=on_field_edit, save_below=True, on_save=on_save_field)
        self.title_field.grid(row=4, column=0, sticky="ew", padx=13, pady=(1, 3))
        self.title_entry = self.title_field.entry          # aliases for the app
        self.title_edit_button = self.title_field.icon_button

        self.author_caption = ctk.CTkLabel(
            self, text="AUTHOR", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=C_MUTED)
        self.author_caption.grid(row=5, column=0, sticky="w", padx=16, pady=(2, 0))

        self.author_field = InlineEdit(
            self, ctk.StringVar(value=""), ctk.CTkFont(size=12),
            placeholder="auto — from the files' tags", accent_text=True,
            on_state_change=on_field_edit, save_below=True, on_save=on_save_field)
        self.author_field.grid(row=6, column=0, sticky="ew", padx=13, pady=(1, 0))

        ctk.CTkFrame(self, height=1, fg_color=C_BORDER).grid(
            row=7, column=0, sticky="ew", padx=16, pady=(9, 8))

        self.author_label = self.author_field.value_label  # alias for the app

        # -- scrolling middle: the selected file's details -----------------
        self.grid_rowconfigure(8, weight=1)
        # A small requested height is what lets grid hand space back to the
        # pinned controls; weight=1 above expands it whenever there is room.
        self.details = ctk.CTkScrollableFrame(
            self, fg_color="transparent", corner_radius=0, height=self.SCROLL_MIN,
            scrollbar_button_color=C_PANEL3, scrollbar_button_hover_color=C_ACCENT)
        self.details.grid(row=8, column=0, sticky="nsew", padx=(10, 4))
        self.details.grid_columnconfigure(0, weight=1)

        self.facts = ctk.CTkFrame(self.details, fg_color="transparent")
        self.facts.grid(row=0, column=0, sticky="ew", padx=6)
        self.facts.grid_columnconfigure(1, weight=1)
        self._fact_rows = {}
        for index, key in enumerate(("Duration", "Chapters", "Format", "Size")):
            ctk.CTkLabel(self.facts, text=key, anchor="w", font=ctk.CTkFont(size=11),
                         text_color=C_MUTED).grid(row=index, column=0, sticky="w", pady=2)
            value = ctk.CTkLabel(self.facts, text="--", anchor="e",
                                 font=ctk.CTkFont(size=11, weight="bold"),
                                 text_color=C_TEXT)
            value.grid(row=index, column=1, sticky="e", pady=2)
            self._fact_rows[key] = value

        # The chapters that will go into the finished book, listed in order.
        # On the MP3 tab this is the whole queue rather than whatever row is
        # highlighted: the panel describes the book being built, and browsing
        # the list must not change what it says.
        self.chapter_rows = ctk.CTkFrame(self.details, fg_color="transparent")
        self.chapter_rows.grid(row=1, column=0, sticky="ew", padx=6, pady=(8, 0))
        self.chapter_rows.grid_columnconfigure(1, weight=1)
        self._chapter_widgets: list = []

        # -- pinned controls: destination, options, actions ----------------
        panel = self.controls = ctk.CTkFrame(self, fg_color=C_PANEL2, corner_radius=10)
        panel.grid(row=9, column=0, sticky="ew", padx=10, pady=(8, 10))
        panel.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(panel, text="SAVE TO", font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=C_MUTED).grid(row=0, column=0, sticky="w",
                                              padx=10, pady=(9, 1))
        destination = ctk.CTkFrame(panel, fg_color="transparent")
        destination.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 2))
        destination.grid_columnconfigure(0, weight=1)
        self.output_label = ctk.CTkLabel(
            destination, text="", anchor="w", justify="left",
            font=ctk.CTkFont(size=11, underline=True), text_color=C_ACCENT,
            cursor=HAND_CURSOR)
        self.output_label.grid(row=0, column=0, sticky="ew")
        self.output_label.bind("<Button-1>", lambda _e: on_open_output())
        ctk.CTkButton(destination, text="Browse…", width=76, height=26,
                      corner_radius=7, fg_color=C_PANEL3, hover_color=C_BORDER,
                      text_color=C_TEXT, font=ctk.CTkFont(size=11, weight="bold"),
                      command=on_change_output).grid(row=0, column=1,
                                                     sticky="e", padx=(8, 0))

        # a hairline between where it saves and what it does
        ctk.CTkFrame(panel, height=1, fg_color=C_BORDER).grid(
            row=2, column=0, sticky="ew", padx=10, pady=(9, 8))

        self.options_slot = ctk.CTkFrame(panel, fg_color="transparent")
        self.options_slot.grid(row=3, column=0, sticky="ew", padx=10)
        self.options_slot.grid_columnconfigure(0, weight=1)

        self.shared_options = ctk.CTkFrame(panel, fg_color="transparent")
        self.shared_options.grid(row=4, column=0, sticky="ew", padx=10)
        self.shared_options.grid_columnconfigure(0, weight=1)

        self.actions_slot = ctk.CTkFrame(panel, fg_color="transparent")
        self.actions_slot.grid(row=5, column=0, sticky="ew", padx=10, pady=(6, 10))
        self.actions_slot.grid_columnconfigure(0, weight=1)

        self.set_output_path(OUTPUT_DIR)
        self.bind("<Configure>", self._fit_to_height)

    # -- keep the footer reachable at any window height -------------------
    def _fit_to_height(self, _event=None) -> None:
        """Scale the artwork so the sticky block and pinned footer always fit.

        Grid will not shrink a widget below its requested size, so with a fixed
        236px cover a short window pushes the footer out of view. Measuring the
        real widgets each time keeps this correct whatever the font sizes do.
        """
        if not hasattr(self, "controls"):
            return
        panel = self.winfo_height()
        if panel < 80:
            return
        fixed = (self.caption_label.winfo_reqheight()
                 + self.title_caption.winfo_reqheight()
                 + self.title_field.winfo_reqheight()
                 + self.author_caption.winfo_reqheight()
                 + self.author_field.winfo_reqheight()
                 + self.controls.winfo_reqheight()
                 + 18                       # the hairline and its padding
                 + self.SCROLL_MIN
                 + 58)                      # the pady between all of the above
        target = max(self.MIN_SIZE, min(self.SIZE, panel - fixed))
        if abs(target - self._cover_size) < 8:
            return
        self._cover_size = target
        for image in (self._placeholder, self._cover_ref):
            if image is not None:
                try:
                    image.configure(size=(target, target))
                except Exception:
                    pass

    def bind_book(self, title_var, title_placeholder: str,
                  author_var,
                  author_placeholder: str = "auto — from the files' tags") -> None:
        """Point both fields at the active tab's values."""
        self.title_field.bind_variable(title_var, title_placeholder)
        self.author_field.bind_variable(author_var, author_placeholder)

    def lock_fields(self) -> None:
        for field in (self.title_field, self.author_field):
            if field.editing:
                field.revert()

    def refresh_edit_icons(self) -> None:
        """Redraw the edit marks and accent text after a theme change."""
        for field in (self.title_field, self.author_field):
            field.rebuild_icon()
            field._refresh_label()

    # -- artwork editing -------------------------------------------------
    def _cover_enter(self, _event=None) -> None:
        """Reveal the change control over the artwork."""
        if self._cover_hover_job is not None:
            try:
                self.after_cancel(self._cover_hover_job)
            except Exception:
                pass
            self._cover_hover_job = None
        if self._cover_enabled:
            self.cover_overlay.place(relx=0, rely=1.0, anchor="sw", relwidth=1.0)

    def _cover_leave(self, _event=None) -> None:
        """Hide it again, after a beat.

        Moving from the artwork onto the control itself fires a leave and an
        enter in no guaranteed order, so a short delay stops it flickering.
        """
        if self._cover_hover_job is not None:
            try:
                self.after_cancel(self._cover_hover_job)
            except Exception:
                pass
        self._cover_hover_job = self.after(90, self.cover_overlay.place_forget)

    def destroy(self) -> None:
        """Same as the drop box: the hide-the-overlay timer outlives a close."""
        if self._cover_hover_job is not None:
            try:
                self.after_cancel(self._cover_hover_job)
            except Exception:
                pass
            self._cover_hover_job = None
        super().destroy()

    def set_cover_actions(self, enabled: bool, can_revert: bool) -> None:
        """Arm hover-to-change, and show Revert only when it would do something."""
        self._cover_enabled = enabled
        if not enabled:
            self.cover_overlay.place_forget()
        if can_revert:
            self.revert_cover_button.grid(row=2, column=0, sticky="ew",
                                          padx=16, pady=(0, 8))
        else:
            self.revert_cover_button.grid_remove()

    LINK_CHARS = 30

    def set_output_path(self, path: Path) -> None:
        """Show where conversions are saved, truncated to fit beside Browse."""
        text = display_path(Path(path))
        if len(text) > self.LINK_CHARS:
            parts = Path(text).parts
            shortened = "…/" + "/".join(parts[-2:]) if len(parts) > 2 else text
            if len(shortened) > self.LINK_CHARS:
                shortened = "…/" + parts[-1]
            if len(shortened) > self.LINK_CHARS:
                shortened = "…" + parts[-1][-(self.LINK_CHARS - 1):]
            text = shortened
        self.output_label.configure(text=text)
        self._fit_to_height()

    def show_placeholder(self) -> None:
        self._current_key = None
        self.cover_label.configure(image=self._placeholder)
        if getattr(self, "cover_hint", None) is not None:
            self.cover_hint.place(relx=0.5, rely=0.86, anchor="center")

        for value in self._fact_rows.values():
            value.configure(text="--")
        self.clear_chapter_list()
        self.set_cover_actions(False, False)

    def clear_chapter_list(self) -> None:
        for widget in self._chapter_widgets:
            widget.destroy()
        self._chapter_widgets = []

    def show_collection(self, items: list, caption: str = "CHAPTERS") -> None:
        """Describe the whole queue: what it adds up to, and in what order."""
        self.clear_chapter_list()
        known = [i for i in items if i.info and i.info.duration]
        total = sum(i.info.duration for i in known)
        self._fact_rows["Duration"].configure(
            text=human_duration(total) if total else "--")
        self._fact_rows["Chapters"].configure(
            text=str(len(items)) if items else "--")
        codecs = {(i.info.codec or "") for i in known if i.info.codec}
        self._fact_rows["Format"].configure(
            text=codecs.pop() if len(codecs) == 1 else
            ("mixed" if codecs else "--"))
        sizes = [i.info.size for i in known if i.info.size]
        self._fact_rows["Size"].configure(
            text=human_size(sum(sizes)) if sizes else "--")
        if not items:
            return
        heading = ctk.CTkLabel(
            self.chapter_rows,
            text=f"{caption}   ({len(items)} in this order)",
            anchor="w", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=C_MUTED)
        heading.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        self._chapter_widgets.append(heading)
        for position, item in enumerate(items, start=1):
            number = ctk.CTkLabel(self.chapter_rows, text=f"{position:02d}",
                                  width=22, anchor="w",
                                  font=ctk.CTkFont(family=MONO_FONT, size=10),
                                  text_color=C_MUTED)
            number.grid(row=position, column=0, sticky="w")
            name = ctk.CTkLabel(
                self.chapter_rows,
                text=elide((item.info.title if item.info and item.info.title
                            else item.path.stem), 28),
                anchor="w", font=ctk.CTkFont(size=11), text_color=C_TEXT)
            name.grid(row=position, column=1, sticky="w", padx=(2, 6))
            length = ctk.CTkLabel(
                self.chapter_rows,
                text=(human_duration(item.info.duration)
                      if item.info and item.info.duration else "--"),
                anchor="e", font=ctk.CTkFont(size=10), text_color=C_MUTED)
            length.grid(row=position, column=2, sticky="e")
            self._chapter_widgets.extend([number, name, length])

    def show_item(self, item: QueueItem) -> None:
        """Fill in the details for the highlighted file.

        Not the title: that names the finished book and is driven by the queue,
        so browsing the list must not overwrite what will be written.
        """
        info = item.info
        self.clear_chapter_list()
        self._fact_rows["Duration"].configure(
            text=human_duration(info.duration) if info else "--")
        self._fact_rows["Chapters"].configure(
            text=str(info.chapters) if info and info.chapters else "--")
        self._fact_rows["Format"].configure(
            text=(info.codec or item.path.suffix.lstrip(".")) if info
            else item.path.suffix.lstrip("."))
        self._fact_rows["Size"].configure(text=human_size(info.size) if info else "--")

    def show_cover(self, key: str, image_path: Optional[Path]) -> None:
        """Called on the UI thread once artwork has been extracted."""
        if key != self._current_key:
            return
        if image_path and Path(image_path).exists():
            if getattr(self, "cover_hint", None) is not None:
                self.cover_hint.place_forget()
        elif getattr(self, "cover_hint", None) is not None:
            self.cover_hint.place(relx=0.5, rely=0.86, anchor="center")
        if image_path and image_path.exists():
            try:
                with Image.open(image_path) as raw:
                    thumb = rounded_thumbnail(raw, self.SIZE)
                image = ctk.CTkImage(light_image=thumb, dark_image=thumb,
                                     size=(self._cover_size, self._cover_size))
                self.cover_label.configure(image=image)
                self._cover_ref = image  # keep a reference alive
                return
            except Exception:
                pass
        self.cover_label.configure(image=self._placeholder)

    def expect_cover(self, key: str) -> None:
        self._current_key = key
        self.cover_label.configure(image=self._placeholder)


# ---------------------------------------------------------------------------
# Log panel
# ---------------------------------------------------------------------------

class LogPopover(ctk.CTkFrame):
    """The status log: a control in the header with a pop-out panel.

    It used to be a card across the bottom of every tab, costing height on
    all of them for something worth reading only when something fails. As a
    control it colours itself when a warning or an error arrives, so the log
    still asks to be looked at when it has something to say.
    """

    #: how big the pop-out wants to be, before it is clamped to the window
    WIDTH = 760
    HEIGHT = 440

    #: how loudly each level asks to be read
    ALERT = {"warn": 1, "err": 2}

    @staticmethod
    def level_colors() -> dict:
        """Built fresh so a theme change can re-apply them."""
        return {"head": C_ACCENT, "cmd": C_INFO, "tool": C_MUTED, "info": C_TEXT,
                "ok": C_OK, "warn": C_WARN, "err": C_ERR}

    def __init__(self, master):
        super().__init__(master, fg_color=C_PANEL2, corner_radius=8,
                         border_width=1, border_color=C_BORDER)
        self.panel: Optional[ctk.CTkFrame] = None
        self.on_toggle: Optional[Callable] = None
        self._open = False
        self._alert = 0
        self._dismiss_binding = None
        self._escape_binding = None
        self._follow_binding = None
        self.window: Optional[tkinter.Toplevel] = None

        self.dot = ctk.CTkLabel(self, text="●", width=10,
                                font=ctk.CTkFont(size=9), text_color=C_MUTED)
        self.dot.grid(row=0, column=0, padx=(8, 5), pady=4)
        self.label = ctk.CTkLabel(self, text="STATUS LOG",
                                  font=ctk.CTkFont(size=10, weight="bold"),
                                  text_color=C_MUTED)
        self.label.grid(row=0, column=1)
        self.chevron = ctk.CTkLabel(self, text="▼", width=12,
                                    font=ctk.CTkFont(size=10, weight="bold"),
                                    text_color=C_MUTED)
        self.chevron.grid(row=0, column=2, padx=(6, 7))
        bind_click_tree(self, lambda _e: self.toggle())
        #: the heading, for anything that wants to measure or read it
        self.toggle_button = self.label
        self._paint()          # green from the start, not grey until something happens

        # Built now and hidden rather than built on demand: the text widget
        # holds the log, so destroying it on close would throw the log away.
        self._build_panel()

        self._file = None
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            self._clear_old_logs()
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self._file = open(LOG_DIR / f"session-{stamp}.log", "a",
                              encoding="utf-8")
        except OSError:
            self._file = None

    def _build_panel(self) -> None:
        """Build the pop-out once, on a window of its own, and hide it.

        It used to be a frame placed over the main window. Two widgets inside
        one window share a drawing surface on macOS, so whenever anything
        underneath repainted itself -- the tab buttons do that the moment the
        pointer touches them -- it painted straight over the log, and putting
        the log away left its picture behind because nothing underneath was
        asked to redraw. A window of its own is composited by macOS instead of
        by Tk, so nothing can draw through it and hiding it really hides it.
        """
        root = self.winfo_toplevel()
        window = self.window = tkinter.Toplevel(root)
        window.withdraw()
        window.overrideredirect(True)      # no title bar; it is a pop-out
        window.transient(root)             # ...and it belongs to this window
        window.configure(bg=C_BORDER)
        try:
            window.attributes("-transparent", False)
        except tkinter.TclError:
            pass
        window.bind("<Escape>", lambda _e: self.close())

        panel = self.panel = ctk.CTkFrame(window, fg_color=C_PANEL,
                                          corner_radius=10, border_width=1,
                                          border_color=C_BORDER)
        panel.pack(fill="both", expand=True)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(panel, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(head, text="STATUS LOG", anchor="w",
                     font=ctk.CTkFont(size=11, weight="bold"),
                     text_color=C_MUTED).grid(row=0, column=0, sticky="w")
        self.clear_button = ctk.CTkButton(
            head, text="Clear", width=54, height=22, corner_radius=6,
            fg_color=C_PANEL2, hover_color=C_PANEL3, text_color=C_MUTED,
            font=ctk.CTkFont(size=10), command=self.clear)
        self.clear_button.grid(row=0, column=2, sticky="e")

        self.text = ctk.CTkTextbox(panel, fg_color=C_BG, text_color=C_TEXT,
                                   border_width=0, corner_radius=8, wrap="none",
                                   font=ctk.CTkFont(family=MONO_FONT, size=11),
                                   scrollbar_button_color=C_PANEL3,
                                   scrollbar_button_hover_color=C_ACCENT)
        self.text.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.refresh_tag_colors()
        self.text.configure(state="disabled")

    @staticmethod
    def _clear_old_logs() -> None:
        """Throw away every earlier session's log.

        One file per launch added up to nothing anyone would read. Clearing
        on the way in rather than on the way out leaves the last session's
        log sitting there afterwards, which is the one worth having if
        something went wrong and the window is already closed.
        """
        for old_log in LOG_DIR.glob("session-*.log"):
            try:
                old_log.unlink()
            except OSError:
                pass                  # in use, or not ours to delete

    def refresh_tag_colors(self) -> None:
        for name, colour in self.level_colors().items():
            try:
                self.text.tag_config(name, foreground=colour)
            except Exception:
                pass

    # -- the pop-out ------------------------------------------------------
    @property
    def collapsed(self) -> bool:
        """True while the log is put away. Named to match the other folds."""
        return not self._open

    def toggle(self, collapse: Optional[bool] = None) -> None:
        wanted_open = (not self._open) if collapse is None else not bool(collapse)
        self.open() if wanted_open else self.close()

    def _place_window(self) -> None:
        """Hang the pop-out under its control, clamped to the main window."""
        root = self.winfo_toplevel()
        width = max(360, min(self.WIDTH, root.winfo_width() - 32))
        height = max(200, min(self.HEIGHT, root.winfo_height() - 140))
        # right-aligned with the control, and never off the window edge
        x = max(root.winfo_rootx() + 8,
                min(self.winfo_rootx() + self.winfo_width() - width,
                    root.winfo_rootx() + root.winfo_width() - width - 8))
        y = self.winfo_rooty() + self.winfo_height() + 6
        self.window.geometry(f"{width}x{height}+{int(x)}+{int(y)}")

    def open(self) -> None:
        """Show the log on its own window, hung under its own control."""
        root = self.winfo_toplevel()
        root.update_idletasks()
        self._place_window()
        self.window.deiconify()
        self.window.lift()
        self._open = True
        self.chevron.configure(text="▲")
        self._alert = 0            # it has been looked at
        self._paint()
        try:
            self.text.see("end")
        except Exception:
            pass
        self._dismiss_binding = root.bind("<Button-1>",
                                          self._dismiss_if_outside, add="+")
        self._escape_binding = root.bind("<Escape>",
                                         lambda _e: self.close(), add="+")
        # A pop-out on its own window does not move with the one it is hung
        # from, so follow it. The binding fires for every descendant, which is
        # why it is only up while the log is open and does nothing for them.
        self._follow_binding = root.bind("<Configure>", self._follow, add="+")
        if self.on_toggle:
            self.on_toggle(False)

    def _follow(self, event) -> None:
        # <Configure> on the window reaches every widget in it, and keeps
        # arriving while the window is being torn down, by which point this
        # control may already be gone.
        try:
            if self._open and getattr(event, "widget", None) is self.winfo_toplevel():
                self._place_window()
        except tkinter.TclError:
            pass

    def destroy(self) -> None:
        """Take the pop-out and the bindings down with the control."""
        try:
            self.close()
        except Exception:
            pass
        try:
            self.window.destroy()
        except Exception:
            pass
        super().destroy()

    def close(self) -> None:
        root = self.winfo_toplevel()
        for attribute, sequence in (("_dismiss_binding", "<Button-1>"),
                                    ("_escape_binding", "<Escape>"),
                                    ("_follow_binding", "<Configure>")):
            binding = getattr(self, attribute, None)
            if binding is not None:
                try:
                    root.unbind(sequence, binding)
                except Exception:
                    pass
                setattr(self, attribute, None)
        try:
            self.window.withdraw()
        except Exception:
            pass
        self._open = False
        self.chevron.configure(text="▼")
        if self.on_toggle:
            self.on_toggle(True)

    def _dismiss_if_outside(self, event) -> None:
        """Close on a click anywhere in the main window but the control.

        A click inside the pop-out never arrives here: it is a window of its
        own, and this is bound to the main one.
        """
        if not self._open:
            return
        target = str(getattr(event, "widget", ""))
        mine = str(self)
        if not (target == mine or target.startswith(mine + ".")):
            self.close()

    def _paint(self) -> None:
        """Colour the control by the worst thing it has to report.

        Green is the resting state rather than grey, so the dot says "all
        well" instead of saying nothing -- the log is closed nearly always,
        and this is the only thing on screen reporting on it.
        """
        colour = (C_ERR if self._alert == 2
                  else C_WARN if self._alert == 1 else C_OK)
        self.dot.configure(text_color=colour)
        self.label.configure(text_color=C_TEXT if self._alert else C_MUTED)

    # -- writing ----------------------------------------------------------
    def append(self, message: str, level: str = "info") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {message}\n"
        try:
            self.text.configure(state="normal")
            start = self.text.index("end-1c")
            self.text.insert("end", line)
            try:
                self.text.tag_add(level, start, f"{start} lineend")
            except Exception:
                pass
            if self._open:
                self.text.see("end")
            self.text.configure(state="disabled")
        except Exception:
            pass
        rank = self.ALERT.get(level, 0)
        if rank > self._alert and not self._open:
            self._alert = rank
            self._paint()
        if self._file:
            try:
                self._file.write(line)
                self._file.flush()
            except OSError:
                pass

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        self._alert = 0
        self._paint()

    def dispose(self) -> None:
        try:
            self.window.destroy()
        except Exception:
            pass
        if self._file:
            try:
                self._file.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Main application window
# ---------------------------------------------------------------------------

class StatusMeter(ctk.CTkFrame):
    """What the app is doing, how far along it is, and how to stop it.

    There is one per tab, sitting directly above that tab's list -- next to
    the work it is describing, rather than stranded at the bottom of the
    window. Tk will not let a widget change master, so each tab owns its own
    and the app writes to all of them together; only one is ever on screen.
    """

    def __init__(self, master, on_cancel: Callable):
        super().__init__(master, fg_color=C_PANEL, corner_radius=12)
        self.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=16, pady=(10, 0))
        top.grid_columnconfigure(1, weight=1)
        self.status_label = ctk.CTkLabel(
            top, text="Ready", anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"), text_color=C_TEXT)
        self.status_label.grid(row=0, column=0, sticky="w")
        self.percent_label = ctk.CTkLabel(
            top, text="", anchor="e",
            font=ctk.CTkFont(family=MONO_FONT, size=11), text_color=C_MUTED)
        self.percent_label.grid(row=0, column=2, sticky="e")

        self.progress = ctk.CTkProgressBar(self, height=10, corner_radius=5,
                                           fg_color=C_PANEL2,
                                           progress_color=C_ACCENT)
        self.progress.grid(row=1, column=0, sticky="ew", padx=16, pady=(6, 10))
        self.progress.set(0)

        self.cancel_button = ctk.CTkButton(
            self, text="Cancel", width=90, height=30, corner_radius=8,
            fg_color=C_PANEL2, hover_color=C_ERR, text_color=C_MUTED,
            font=ctk.CTkFont(size=11), state="disabled", command=on_cancel)
        self.cancel_button.grid(row=0, column=1, rowspan=2, sticky="e",
                                padx=(0, 16))


class ToolkitApp(ctk.CTk, TkinterDnD.DnDWrapper):
    """The Audiobook Toolkit main window."""

    #: shown in the editor's scope switch for the whole loaded set
    EDITOR_ALL_FILES = "All files as one recording"

    def __init__(self):
        super().__init__()
        self.TkdndVersion = TkinterDnD._require(self)

        self.title(APP_NAME)
        self.geometry("1240x880")
        self.minsize(1080, 760)
        self.configure(fg_color=C_BG)
        try:
            self.tk.call("tk", "appname", APP_NAME)
        except Exception:
            pass
        self._quieten_resize_events()

        # -- state --------------------------------------------------------
        self.ui_queue: queue.Queue = queue.Queue()
        self.busy = False
        #: which action button started the job in hand, so it can stop it
        self._job_button: Optional[str] = None
        self.runner = Runner(self._log_from_worker, self._progress_from_worker)
        self.sleep_guard = SleepGuard()
        self.meta_pool = ThreadPoolExecutor(max_workers=3,
                                            thread_name_prefix="probe")
        self._last_progress_push = 0.0
        self._overwrite = False
        self._partial_output: Optional[Path] = None
        self._current_items: list = []
        self._merge_title_is_auto = True
        self._aax_title_is_auto = True
        self._mp3_title_is_auto = True
        self._aax_author_is_auto = True
        self._mp3_author_is_auto = True
        self._merge_author_is_auto = True
        self._cover_refs: dict = {}

        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        self._output_notice = self._restore_output_dir()
        # applied before any widget exists, so everything is built in colour
        self.theme_name = str(load_settings().get("theme") or DEFAULT_THEME)
        if not set_theme_colors(self.theme_name):
            self.theme_name = DEFAULT_THEME
            set_theme_colors(DEFAULT_THEME)
        self.scroll_router = ScrollRouter(self)

        # -- layout -------------------------------------------------------
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0, minsize=CoverPanel.WIDTH)
        # one full-height row: the log moved to the header, so nothing else
        # competes for the space below the tabs
        self.grid_rowconfigure(1, weight=1)

        self._build_header()

        # the sidebar holds each tab's controls, so it has to exist first
        self.cover_panel = CoverPanel(self, on_open_output=self.open_output_folder,
                                      on_change_output=self.change_output_folder,
                                      on_change_cover=self.change_cover,
                                      on_revert_cover=self.revert_cover,
                                      on_field_edit=self._book_field_edit,
                                      on_save_field=self._save_book_field)
        self.cover_panel.grid(row=1, column=1, sticky="nsew",
                              padx=(0, 14), pady=(0, 14))

        self.overwrite_var = ctk.BooleanVar(value=False)
        self._sidebar_checkbox(self.cover_panel.shared_options,
                               "Overwrite existing files", self.overwrite_var, 0)

        #: one status meter per tab, all written to together
        self.meters: list = []
        self._build_tabs()


        self.protocol("WM_DELETE_WINDOW", self.on_close)
        if IS_MACOS:
            self.bind("<Command-o>", lambda _e: self._active_tab_browse_files())
            self.bind("<Command-Shift-O>", lambda _e: self.open_output_folder())
        else:
            self.bind("<Control-o>", lambda _e: self._active_tab_browse_files())
            self.bind("<Control-Shift-O>", lambda _e: self.open_output_folder())

        self._closing = False
        self._available_update: Optional[ReleaseInfo] = None
        self._timers = [
            self.after(60, self._drain_ui_queue),
            self.after(180, self._startup_report),
            self.after(320, lambda: self._load_launch_arguments(sys.argv[1:])),
            self.after(2000, self._check_for_updates_async),
        ]

    # ------------------------------------------------------------------ UI
    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color=C_PANEL, corner_radius=12)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(14, 10))
        header.grid_columnconfigure(1, weight=1)

        title_box = ctk.CTkFrame(header, fg_color="transparent")
        title_box.grid(row=0, column=0, sticky="w", padx=(16, 10), pady=12)
        # Just the name. The strapline underneath said what the tabs already
        # say, and cost the header a second line on every screen.
        ctk.CTkLabel(title_box, text=APP_NAME, anchor="w",
                     font=ctk.CTkFont(size=19, weight="bold"),
                     text_color=C_TEXT).pack(anchor="w")

        right = ctk.CTkFrame(header, fg_color="transparent")
        right.grid(row=0, column=2, sticky="e", padx=16, pady=10)
        right.grid_columnconfigure(0, weight=1)

        # theme picker at the very top right
        picker = ctk.CTkFrame(right, fg_color="transparent")
        picker.grid(row=0, column=0, sticky="e")
        # Hidden until a newer GitHub release is found so the header stays
        # uncluttered whenever the app is already up to date.
        self.update_button = ctk.CTkButton(
            picker, text="↑ Update", height=24, width=92, corner_radius=12,
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER, text_color="#ffffff",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_update_clicked)
        self.update_button.grid(row=0, column=0, padx=(0, 12))
        self.update_button.grid_remove()
        # The log lives up here now: it is the same on every tab, and worth
        # opening only when something has gone wrong, so it earns a control
        # rather than a strip of every screen.
        self.log_panel = LogPopover(picker)
        self.log_panel.grid(row=0, column=1, padx=(0, 14))
        ctk.CTkLabel(picker, text="THEME",
                     font=ctk.CTkFont(size=9, weight="bold"),
                     text_color=C_MUTED).grid(row=0, column=2, padx=(0, 8))
        self.theme_picker = ThemePicker(picker, self.theme_name, self.apply_theme)
        self.theme_picker.grid(row=0, column=3)

        # The tools used to be listed up here. They belong in the status log:
        # which one is running is a detail of the work, not a headline, and a
        # row of green dots that says "nothing is wrong" earns no space. A
        # missing tool still says so in the log, in red, and still stops the
        # app to explain itself.



    def apply_theme(self, name: str, persist: bool = True) -> None:
        """Switch the accent colour everywhere, right now."""
        if name not in THEMES:
            return
        previous = {C_ACCENT: None, C_ACCENT_HOVER: None, C_DROP_ACTIVE: None}
        before = (C_ACCENT, C_ACCENT_HOVER, C_DROP_ACTIVE)
        if not set_theme_colors(name):
            return
        replacements = {old: new for old, new in
                        zip(before, (C_ACCENT, C_ACCENT_HOVER, C_DROP_ACTIVE))
                        if old != new}
        if replacements:
            recolour_widgets(self, replacements)
            self.log_panel.refresh_tag_colors()
            self.cover_panel.refresh_edit_icons()
            # these read the constants when they run, so nudge them
            self._refresh_action_buttons()
            for zone in (self.aax_drop, self.mp3_drop, self.merge_drop):
                zone.highlight(False)
        self._mark_theme(name)
        self.theme_name = name
        self.apply_icon_colour(name)
        if persist:
            self.log(f"Theme set to {name}.", "ok")
            if IS_MACOS:
                queued, detail = stage_icon_repaint(THEMES[name][0])
                if queued:
                    self.log("App icon repainted — the Dock icon changed just now; "
                             "the Finder icon updates when you quit the app.", "info")
                else:
                    self.log(f"The Dock icon changed, but the bundle icon was left "
                             f"alone: {detail}.", "info")
            save_settings({"theme": name})

    def apply_icon_colour(self, name: str) -> None:
        """Repaint the icon of the running app, right now.

        Tk 9 forwards ``wm iconphoto -default`` to setApplicationIconImage on
        macOS, which changes the Dock icon of this process without touching the
        signed bundle at all. Kept on the instance because Tk does not hold a
        reference to the image and it would otherwise be collected.
        """
        accent = THEMES.get(name, THEMES[DEFAULT_THEME])[0]
        try:
            from PIL import ImageTk
            self._dock_icon = ImageTk.PhotoImage(render_app_icon(accent, 512))
            self.wm_iconphoto(True, self._dock_icon)
        except Exception as exc:                       # cosmetic; never fatal
            self.log(f"Could not update the Dock icon: {exc}", "warn")

    def _mark_theme(self, name: str) -> None:
        """Show the chosen colour in the picker's square."""
        picker = getattr(self, "theme_picker", None)
        if picker is not None:
            picker.set_current(name)

    def _build_tabs(self) -> None:
        self.tabs = TabBar(self, [AAX_TAB_NAME, MP3_TAB_NAME, MERGE_TAB_NAME])
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=(14, 10), pady=(0, 14))

        self.tab_aax = self.tabs.page(AAX_TAB_NAME)
        self.tab_mp3 = self.tabs.page(MP3_TAB_NAME)
        self.tab_merge = self.tabs.page(MERGE_TAB_NAME)
        self.tab_editor = self.tab_mp3

        self._build_aax_tab(self.tab_aax)
        self._build_editor_tab(self.tab_mp3)
        self._build_merge_tab(self.tab_merge)

        # only now that every tab's controls exist can switching swap them
        self.tabs.on_change = self._show_tab_controls
        self._show_tab_controls(self.tabs.get())
        self._mark_theme(self.theme_name)
        # the bundle icon may lag the saved theme (it is only swapped in after a
        # quit), so paint the Dock icon from the theme itself on every launch
        self.apply_icon_colour(self.theme_name)
        self.cover_panel.title_field.entry.bind(
            "<Key>", lambda _e: self._mark_book_edited("title"), add="+")
        self.cover_panel.author_field.entry.bind(
            "<Key>", lambda _e: self._mark_book_edited("author"), add="+")

    # -- Advanced Editor -------------------------------------------------
    def _editor_colours(self) -> dict:
        """The palette the editor widgets draw with, resolved per theme."""
        def rgb(value):
            raw = value.lstrip("#")
            return tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))
        return {
            "panel": C_PANEL, "panel2": C_PANEL2, "accent": C_ACCENT,
            "muted": C_MUTED, "text": C_TEXT, "mark": C_MUTED,
            "panel2_rgb": rgb(C_PANEL2), "muted_rgb": rgb(C_MUTED),
            "wave_rgb": rgb(C_ACCENT), "pause_rgb": rgb(C_DROP_ACTIVE),
            "found": "#35c46a", "accent_hover": C_ACCENT_HOVER,
            "border": C_BORDER, "panel3": C_PANEL3,
            "wave_dim_rgb": tuple(
                int(a + (b - a) * 0.55) for a, b in
                zip(rgb(C_ACCENT), rgb(C_PANEL2))),
        }

    def _build_editor_tab(self, parent) -> None:
        # Top to bottom: the uploader, the waveform, the controls that act
        # on it, how far along they are, then the cuts.
        parent.grid_columnconfigure(0, weight=1)
        # the cuts are the point of this tab, so the list keeps a floor on its
        # height rather than being squeezed out by the drop zone and waveform
        parent.grid_rowconfigure(4, weight=1, minsize=268)

        self.editor_timeline = audio_analysis.Timeline()
        self.editor_marks: list = []          # cuts, in timeline seconds
        #: True once Find Chapters or a manual cut/edit has customised the
        #: chapter map; False while marks simply mirror one chapter per file.
        self._editor_marks_custom: bool = False
        #: "all" shows the files as one recording; an int shows just that file
        self.editor_scope = "all"
        self.editor_last_split: list = []
        #: the cuts as they stood when they were last split
        self._editor_split_signature: tuple = ()
        #: the artwork for the book being built here -- the editor has no queue
        #: to take one from, so it holds its own
        self.editor_cover: Optional[Path] = None
        self.editor_split_status: dict = {}
        #: chapters opened out to show their own waveform
        self.editor_expanded: set = set()
        #: chapters ticked for combining
        self.editor_ticked: set = set()
        self._editor_tick: Optional[str] = None
        self._editor_split_durations: dict = {}
        self.editor_selected_mark: Optional[int] = None
        self.editor_levels = audio_analysis.LevelSettings()
        self.editor_player = advanced_editor.Player(
            on_state=lambda playing: self.post(
                lambda: self._editor_playing(playing)))

        # The uploader folds away rather than vanishing, the same way the
        # status log does -- files get added throughout a session, so the way
        # back has to stay in view.
        self.editor_drop_card = ctk.CTkFrame(parent, fg_color=C_PANEL,
                                             corner_radius=12)
        self.editor_drop_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.editor_drop_card.grid_columnconfigure(0, weight=1)

        head = ctk.CTkFrame(self.editor_drop_card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 0))
        head.grid_columnconfigure(1, weight=1)
        self.editor_drop_toggle = ctk.CTkButton(
            head, text="▼  ADD FILES", width=118, height=24, corner_radius=6,
            fg_color="transparent", hover_color=C_PANEL2, text_color=C_MUTED,
            anchor="w", font=ctk.CTkFont(size=11, weight="bold"),
            command=self.toggle_editor_drop)
        self.editor_drop_toggle.grid(row=0, column=0, sticky="w")
        self.editor_drop_summary = ctk.CTkLabel(
            head, text="", anchor="w", font=ctk.CTkFont(size=11),
            text_color=C_MUTED)
        self.editor_drop_summary.grid(row=0, column=1, sticky="w", padx=(4, 0))
        self.editor_drop_browse = ctk.CTkButton(
            head, text="Add files…", width=86, height=22, corner_radius=6,
            fg_color=C_PANEL2, hover_color=C_PANEL3, text_color=C_MUTED,
            font=ctk.CTkFont(size=10), command=lambda: self._editor_browse())
        self.editor_drop_browse.grid(row=0, column=2, sticky="e")

        self.editor_drop = DropZone(
            self.editor_drop_card,
            "Drop .mp3 or .m4b audiobook files or a folder here",
            "Build one .m4b directly   ·   one chapter per file, or click "
            "Find Chapters to detect chapters by ear",
            on_files=self._editor_add,
            on_browse=lambda: self._editor_browse(),
            on_browse_folder=lambda: self._editor_browse(folder=True))
        self.mp3_drop = self.editor_drop
        self.editor_drop.grid(row=1, column=0, sticky="ew", padx=10,
                              pady=(6, 10))
        self.editor_drop_collapsed = False
        #: set once the person has opened or closed it themselves
        self._editor_drop_touched = False

        # ---- how the chapters get found ----
        # The file being edited moved to the waveform's own header: it says
        # what the waveform is showing, which is where anyone looks for it,
        # and it left this row the space its controls needed.
        picker = ctk.CTkFrame(parent, fg_color=C_PANEL, corner_radius=12)
        picker.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        picker.grid_columnconfigure(1, weight=1)
        self.editor_file_facts = ctk.CTkLabel(
            picker, text="", font=ctk.CTkFont(size=11), text_color=C_MUTED)
        self.editor_file_facts.grid(row=0, column=0, sticky="w",
                                    padx=(14, 10), pady=11)
        # What the listening uses, kept beside the button that starts it --
        # a model and a word list are settings for Find Chapters, not for the
        # book, so the sidebar was the wrong home for them.
        self.editor_model_var = ctk.StringVar(
            value=str(load_settings().get("editor_model")
                      or audio_analysis.DEFAULT_MODEL))
        self.editor_model_menu = ctk.CTkOptionMenu(
            picker, variable=self.editor_model_var,
            values=list(audio_analysis.WHISPER_MODELS), width=104, height=28,
            font=ctk.CTkFont(size=11), command=self._editor_model_chosen,
            fg_color=C_PANEL2, button_color=C_PANEL2,
            button_hover_color=C_ACCENT_HOVER, dropdown_fg_color=C_PANEL2)
        self.editor_model_menu.grid(row=0, column=2, padx=(6, 0))
        self.editor_words = advanced_editor.WordsPicker(
            picker, self._editor_colours(),
            on_change=self._editor_set_words,
            in_use=lambda: audio_analysis.division_words_in_use(),
            extras=lambda: audio_analysis.EXTRA_DIVISIONS,
            on_remove=self._editor_remove_word)
        self.editor_words.grid(row=0, column=3, padx=(6, 0))
        bind_click_tree(self.editor_words, lambda _e: self.editor_words.toggle())

        # the primary action lives with the files, and changes as the work
        # moves along: find -> split -> hand over
        self.editor_primary = ctk.CTkButton(
            picker, text="Find Chapters", width=176, height=30,
            corner_radius=8, fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._editor_primary_action)
        self.editor_primary.grid(row=0, column=4, padx=(8, 8))
        self._remember_resting(self.editor_primary)
        ctk.CTkButton(picker, text="Clear", width=54, height=26,
                      corner_radius=6, fg_color="transparent",
                      hover_color=C_PANEL2, text_color=C_MUTED,
                      font=ctk.CTkFont(size=11), command=self._editor_clear
                      ).grid(row=0, column=5, padx=(0, 12))

        # ---- the waveform ----
        wave_card = ctk.CTkFrame(parent, fg_color=C_PANEL, corner_radius=12)
        wave_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        wave_card.grid_columnconfigure(0, weight=1)
        header = ctk.CTkFrame(wave_card, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(9, 0))
        header.grid_columnconfigure(2, weight=1)
        # folds away like the uploader, for when the cuts are what matter
        self.editor_wave_toggle = ctk.CTkButton(
            header, text="▼  WAVEFORM", width=112, height=24, corner_radius=6,
            fg_color="transparent", hover_color=C_PANEL2, text_color=C_MUTED,
            anchor="w", font=ctk.CTkFont(size=11, weight="bold"),
            command=self.toggle_editor_wave)
        self.editor_wave_toggle.grid(row=0, column=0, sticky="w")
        self.editor_wave_hint = ctk.CTkLabel(
            header, text="double-click to add a cut  ·  drag to move  "
                         "·  ▶ to hear it",
            font=ctk.CTkFont(size=10), text_color=C_MUTED)
        self.editor_wave_hint.grid(row=0, column=1, sticky="w", padx=(8, 0))
        # which file the waveform is showing -- the far right of the card it
        # belongs to
        ctk.CTkLabel(header, text="EDITING",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=C_MUTED).grid(row=0, column=3, sticky="e",
                                              padx=(10, 8))
        self.editor_file_menu = ctk.CTkOptionMenu(
            header, values=["— nothing loaded —"], width=280, height=28,
            font=ctk.CTkFont(size=12), command=self._editor_pick_scope,
            fg_color=C_PANEL2, button_color=C_PANEL2,
            button_hover_color=C_ACCENT_HOVER, dropdown_fg_color=C_PANEL2)
        self.editor_file_menu.grid(row=0, column=4, sticky="e")
        # order decides how the files are laid end to end, so it is editable
        self.editor_up_button = ctk.CTkButton(
            header, text="▲", width=28, height=26, corner_radius=6,
            fg_color="transparent", hover_color=C_PANEL2, text_color=C_MUTED,
            font=ctk.CTkFont(size=11),
            command=lambda: self._editor_move_file(-1))
        self.editor_up_button.grid(row=0, column=5, padx=(8, 0))
        self.editor_down_button = ctk.CTkButton(
            header, text="▼", width=28, height=26, corner_radius=6,
            fg_color="transparent", hover_color=C_PANEL2, text_color=C_MUTED,
            font=ctk.CTkFont(size=11),
            command=lambda: self._editor_move_file(1))
        self.editor_down_button.grid(row=0, column=6, padx=(2, 0))
        self.editor_wave = advanced_editor.Waveform(
            wave_card, self._editor_colours(),
            on_add=self._editor_add_mark, on_move=self._editor_move_mark,
            on_select=self._editor_select_mark, on_scrub=self._editor_scrub)
        self.editor_wave.grid(row=1, column=0, sticky="ew", padx=10, pady=(6, 10))
        self.editor_wave_collapsed = False

        # ---- the cuts ----
        self._status_meter(parent, 3)
        list_card = ctk.CTkFrame(parent, fg_color=C_PANEL, corner_radius=12)
        list_card.grid(row=4, column=0, sticky="nsew")
        list_card.grid_columnconfigure(0, weight=1)
        list_card.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(list_card, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(11, 4))
        bar.grid_columnconfigure(1, weight=1)
        self.editor_list_caption = ctk.CTkLabel(
            bar, text="CHAPTER CUTS", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=C_MUTED)
        self.editor_list_caption.grid(row=0, column=0, sticky="w")
        self.editor_rename_all_button = ctk.CTkButton(
            bar, text="Rename all…", width=92, height=24, corner_radius=6,
            fg_color=C_PANEL2, hover_color=C_PANEL3, text_color=C_MUTED,
            font=ctk.CTkFont(size=11),
            command=self._editor_open_bulk_rename)
        self.editor_rename_all_button.grid(row=0, column=2, sticky="e", padx=(8, 0))
        self.editor_combine_button = ctk.CTkButton(
            bar, text="Combine", width=84, height=24, corner_radius=6,
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._editor_combine_ticked)
        self.editor_combine_button.grid(row=0, column=3, sticky="e", padx=(8, 0))
        self.editor_combine_button.grid_remove()
        ctk.CTkLabel(bar, text="● certain    ◐ likely    ○ guess",
                     font=ctk.CTkFont(size=10), text_color=C_MUTED
                     ).grid(row=0, column=1, sticky="e")
        self.editor_chapters = advanced_editor.ChapterList(
            list_card, self._editor_colours(),
            on_select=self._editor_select_mark,
            on_rename=self._editor_rename_mark,
            on_delete=self._editor_delete_mark,
            on_preview=self._editor_preview_mark,
            on_toggle_expand=self._editor_toggle_chapter,
            on_seek=self._editor_seek_chapter,
            on_toggle_play=self._editor_toggle_chapter_play,
            on_split=self._editor_split_here,
            on_tick=self._editor_tick_chapter)
        self.editor_chapters.grid(row=1, column=0, sticky="nsew",
                                  padx=10, pady=(0, 10))

        self._build_editor_controls()
        register_drop_tree(self.cover_panel.cover_holder, self._drop_cover)
        handler = self._make_editor_drop_handler()
        self.editor_drop.enable_drop(handler)
        register_drop_tree(self.editor_drop_card, handler)
        self._editor_refresh()

    def _build_editor_controls(self) -> None:
        """Unified sidebar controls for MP3 -> M4B and chapter editing."""
        self.mp3_title_var = ctk.StringVar(value="")
        self.mp3_author_var = ctk.StringVar(value="")
        self.mp3_title_placeholder = "auto — from the files' album tag or names"
        self.editor_title_var = self.mp3_title_var
        self.editor_author_var = self.mp3_author_var
        self.editor_title_placeholder = self.mp3_title_placeholder
        self._editor_title_is_auto = True
        self._editor_author_is_auto = True
        self._mp3_title_is_auto = True
        self._mp3_author_is_auto = True

        self.editor_options = ctk.CTkFrame(self.cover_panel.options_slot,
                                           fg_color="transparent")
        self.mp3_options = self.editor_options
        self.editor_options.grid_columnconfigure(0, weight=1)

        row = 0
        ctk.CTkLabel(self.editor_options, text="QUALITY", anchor="w",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=C_MUTED).grid(row=row, column=0, sticky="w")
        row += 1
        self.mp3_quality_var = ctk.StringVar(value=DEFAULT_M4B_QUALITY)
        self.mp3_quality_menu = ctk.CTkOptionMenu(
            self.editor_options, values=list(M4B_QUALITY),
            variable=self.mp3_quality_var, height=28, corner_radius=8,
            fg_color=C_PANEL3, button_color=C_BORDER, button_hover_color=C_ACCENT,
            text_color=C_TEXT, dropdown_fg_color=C_PANEL2,
            dropdown_text_color=C_TEXT, dropdown_hover_color=C_ACCENT,
            font=ctk.CTkFont(size=11))
        self.mp3_quality_menu.grid(row=row, column=0, sticky="ew", pady=(2, 6))
        row += 1
        self.mp3_art_var = ctk.BooleanVar(value=True)
        self._sidebar_checkbox(self.editor_options, "Keep artwork & tags",
                               self.mp3_art_var, row)
        row += 1

        # on by default: uneven levels are the common complaint, and when
        # building an M4B the AAC encode is already happening anyway
        self.editor_fix_levels_var = ctk.BooleanVar(value=True)
        self.mp3_levels_var = self.editor_fix_levels_var
        ctk.CTkCheckBox(
            self.editor_options, text="Fix levels",
            variable=self.editor_fix_levels_var, onvalue=True, offvalue=False,
            command=self._editor_levels_changed, checkbox_width=18,
            checkbox_height=18, corner_radius=5, border_width=2,
            font=ctk.CTkFont(size=12), fg_color=C_ACCENT,
            hover_color=C_ACCENT_HOVER).grid(row=row, column=0, sticky="w",
                                             pady=(4, 0))
        row += 1
        self.editor_levels_note = ctk.CTkLabel(
            self.editor_options, text="", justify="left", wraplength=270,
            font=ctk.CTkFont(size=11), text_color=C_MUTED)
        self.mp3_levels_note = self.editor_levels_note
        self.editor_levels_note.grid(row=row, column=0, sticky="w", pady=(2, 6))
        row += 1

        self.editor_advanced_button = ctk.CTkButton(
            self.editor_options, text="►  Advanced audio", height=24,
            corner_radius=6, fg_color="transparent", hover_color=C_PANEL2,
            text_color=C_MUTED, anchor="w", font=ctk.CTkFont(size=11),
            command=self._editor_toggle_advanced)
        self.editor_advanced_button.grid(row=row, column=0, sticky="w")
        row += 1
        self.editor_advanced = ctk.CTkFrame(self.editor_options,
                                            fg_color="transparent")
        self.editor_advanced.grid(row=row, column=0, sticky="ew")
        self.editor_advanced.grid_remove()
        self.editor_advanced_open = False
        self._build_editor_advanced(self.editor_advanced)

        self.editor_actions = ctk.CTkFrame(self.cover_panel.actions_slot,
                                           fg_color="transparent")
        self.mp3_actions = self.editor_actions
        self.editor_actions.grid_columnconfigure(0, weight=1)
        self.editor_summary = ctk.CTkLabel(
            self.editor_actions, text="", justify="left", wraplength=270,
            font=ctk.CTkFont(size=11), text_color=C_MUTED)
        self.editor_summary.grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.mp3_button = self._sidebar_action(
            self.editor_actions, "Build M4B Audiobook",
            self.start_m4b_conversion, 1, primary=True)
        self.editor_apply_m4b_button = self._sidebar_action(
            self.editor_actions, "Apply Chapters to M4B",
            self._editor_apply_chapters_to_m4b, 2, primary=True)
        self.editor_apply_m4b_button.grid_remove()
        self.editor_split_button = self._sidebar_action(
            self.editor_actions, "Split into MP3s", self._editor_split, 3,
            primary=False)
        self.editor_find_button = self.editor_primary
        self.editor_send_button = self.editor_split_button
        self._editor_model_chosen(self.editor_model_var.get())
        saved = load_settings()
        audio_analysis.set_removed_divisions(
            w for w in re.split(r"[,;/]",
                                str(saved.get("editor_removed_words") or ""))
            if w.strip())
        self._editor_set_words(
            [w for w in re.split(r"[,;/]", str(saved.get("editor_words") or ""))
             if w.strip()], persist=False)
        self._editor_levels_changed()

    def _build_editor_advanced(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        self.editor_gain_var = ctk.DoubleVar(value=0.0)
        self.editor_highpass_var = ctk.BooleanVar(value=False)
        self.editor_lowpass_var = ctk.BooleanVar(value=False)
        self.editor_compress_var = ctk.BooleanVar(value=False)
        self.editor_fade_var = ctk.BooleanVar(value=False)

        gain_row = ctk.CTkFrame(parent, fg_color="transparent")
        gain_row.grid(row=0, column=0, sticky="ew", pady=(4, 0))
        gain_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(gain_row, text="Gain", font=ctk.CTkFont(size=11),
                     text_color=C_MUTED, width=40, anchor="w"
                     ).grid(row=0, column=0, sticky="w")
        self.editor_gain_label = ctk.CTkLabel(
            gain_row, text="0.0 dB", font=ctk.CTkFont(family=MONO_FONT, size=11),
            text_color=C_TEXT, width=58, anchor="e")
        self.editor_gain_label.grid(row=0, column=2, sticky="e")
        ctk.CTkSlider(gain_row, from_=-12, to=12, number_of_steps=96,
                      variable=self.editor_gain_var, height=14,
                      command=lambda _v: self._editor_levels_changed(),
                      button_color=C_ACCENT, button_hover_color=C_ACCENT_HOVER,
                      progress_color=C_ACCENT).grid(row=0, column=1,
                                                    sticky="ew", padx=6)
        for index, (label, var) in enumerate((
                ("High-pass 80 Hz  (cuts rumble)", self.editor_highpass_var),
                ("Low-pass 12 kHz  (tames hiss)", self.editor_lowpass_var),
                ("Even out loud and quiet parts", self.editor_compress_var),
                ("Fade in and out of each chapter", self.editor_fade_var)), start=1):
            ctk.CTkCheckBox(
                parent, text=label, variable=var, onvalue=True, offvalue=False,
                command=self._editor_levels_changed, checkbox_width=16,
                checkbox_height=16, corner_radius=4, border_width=2,
                font=ctk.CTkFont(size=11), fg_color=C_ACCENT,
                hover_color=C_ACCENT_HOVER).grid(row=index, column=0,
                                                 sticky="w", pady=(4, 0))

    def _editor_toggle_advanced(self) -> None:
        self.editor_advanced_open = not self.editor_advanced_open
        if self.editor_advanced_open:
            self.editor_advanced.grid()
            self.editor_advanced_button.configure(text="▼  Advanced audio")
        else:
            self.editor_advanced.grid_remove()
            self.editor_advanced_button.configure(text="►  Advanced audio")

    # -- Advanced Editor: loading files ----------------------------------
    def _make_editor_drop_handler(self):
        def handler(event):
            self.editor_drop.highlight(False)
            self._editor_add(parse_drop_data(self, event.data))
            return event.action
        return handler

    def _editor_browse(self, folder: bool = False) -> None:
        if folder:
            chosen = filedialog.askdirectory(
                title="Select a folder of audiobook files",
                initialdir=str(Path.home() / "Desktop"))
            paths = [Path(chosen)] if chosen else []
        else:
            patterns = " ".join(f"*{ext}" for ext in sorted(MP3_IN_EXTS | M4B_EXTS))
            picked = filedialog.askopenfilenames(
                title="Select audio files", initialdir=str(Path.home() / "Desktop"),
                filetypes=[("Audio files", patterns),
                           ("All files", "*.*")])
            paths = [Path(p) for p in picked]
        if paths:
            self._editor_add(paths)

    def _editor_add(self, paths: Iterable[Path]) -> None:
        allowed = MP3_IN_EXTS | M4B_EXTS
        raw_paths = [Path(p) for p in paths]
        has_folder = False
        for p in raw_paths:
            try:
                if p.is_dir():
                    has_folder = True
                    break
            except OSError:
                pass
        if not has_folder:
            skipped: list = []
            files = collect_audio_files(raw_paths, allowed, skipped)
            self._editor_add_collected(files, skipped)
            return
        self.set_status("Looking through the folder…")

        def scan():
            skipped: list = []
            try:
                files = collect_audio_files(raw_paths, allowed, skipped)
            except Exception as exc:
                self._log_from_worker(f"Could not read the folder: {exc}", "err")
                files = []
            self.post(lambda: self._editor_add_collected(files, skipped))

        threading.Thread(target=scan, daemon=True, name="editor-folder-scan").start()

    def _editor_add_collected(self, files: list, skipped: Optional[list] = None) -> None:
        if not self.busy:
            self.set_status("Ready")
        if skipped:
            self.log(f"Skipped {len(skipped)} unfinished download(s).", "warn")
        known = {str(c.path.resolve()) for c in self.editor_timeline.clips}
        fresh = [p for p in files if str(p.resolve()) not in known]
        if not fresh:
            if files:
                self.log("Those files are already loaded in MP3 → M4B.", "info")
            else:
                wanted = ", ".join(sorted(MP3_IN_EXTS | M4B_EXTS))
                self.log(f"Nothing added — {MP3_TAB_NAME} accepts: {wanted}", "warn")
            return
        for path in sorted(fresh, key=lambda p: natural_key(p.name)):
            self.editor_timeline.clips.append(audio_analysis.Clip(path=path))
        self.editor_timeline.restack()
        self.log(f"Added {len(fresh)} file(s) to {MP3_TAB_NAME}. They are "
                 f"treated as one recording, in the order shown.", "ok")
        # get out of the way once, but never fight someone who reopened it
        if not self._editor_drop_touched:
            self.toggle_editor_drop(True)
        self._editor_sync_file_marks()
        self._editor_suggest_book_meta()
        self._editor_refresh()
        self._editor_read_clips()

    def _editor_sync_file_marks(self) -> None:
        """Keep one chapter row per loaded file until Find Chapters or edits take over.

        Shows every chapter that Build M4B Audiobook will create right away,
        with its tag title or filename, while mutating existing Candidate
        objects in place so ticks, renames, and row widgets stay stable as
        durations finish probing.
        """
        if self._editor_marks_custom:
            return
        clips = self.editor_timeline.clips
        if not clips:
            self.editor_marks = []
            return
        existing = {}
        for mark in self.editor_marks:
            src = getattr(mark, "_file_key", None)
            if src:
                existing[src] = mark
        fresh = []
        for clip in clips:
            key = str(clip.path)
            tag_title = (clip.info.title if clip.info and getattr(clip.info, "title", "")
                         else clip.path.stem)
            mark = existing.get(key)
            if mark is not None:
                mark.time = clip.offset
                if not mark.user_named:
                    mark.title = tag_title
            else:
                mark = audio_analysis.Candidate(
                    time=clip.offset, kind="custom", title=tag_title,
                    explicit=True, confidence="high",
                    user_named=False, from_file=True)
                mark._file_key = key
            fresh.append(mark)
        self.editor_marks = fresh

    def _editor_has_custom_cuts(self) -> bool:
        """True when the current marks include detected or manually edited cuts."""
        return bool(self.editor_marks) and (
            self._editor_marks_custom
            or any(not getattr(m, "from_file", False) for m in self.editor_marks))

    def _editor_suggest_book_meta(self) -> None:
        """Auto-fill sidebar title and author from loaded clips until user edits.

        Never overwrites a field the user currently has open for editing, and
        avoids redundant StringVar writes so Tk does not redraw labels on every
        background clip probe.
        """
        clips = self.editor_timeline.clips
        on_tab = self.tabs.get() == MP3_TAB_NAME
        editing_title = on_tab and self.cover_panel.title_field.editing
        editing_author = on_tab and self.cover_panel.author_field.editing
        if not clips:
            if self._mp3_title_is_auto and not editing_title and self.mp3_title_var.get() != "":
                self.mp3_title_var.set("")
            if self._mp3_author_is_auto and not editing_author and self.mp3_author_var.get() != "":
                self.mp3_author_var.set("")
            return
        pseudo = [QueueItem(path=c.path, info=c.info) for c in clips]
        if self._mp3_title_is_auto and not editing_title:
            suggested = suggest_merge_title(pseudo)
            if self.mp3_title_var.get() != suggested:
                self.mp3_title_var.set(suggested)
        if self._mp3_author_is_auto and not editing_author:
            author = ""
            for c in clips:
                if c.info and getattr(c.info, "author", ""):
                    author = c.info.author
                    break
            if self.mp3_author_var.get() != author:
                self.mp3_author_var.set(author)

    def _editor_schedule_wave_refresh(self, delay: int = 600) -> None:
        """Coalesce waveform redraws while a batch of files is still reading."""
        if getattr(self, "_editor_wave_job", None) is not None:
            return
        def run():
            self._editor_wave_job = None
            if not self.editor_timeline.clips:
                return
            if not getattr(self, "editor_wave_collapsed", False):
                view = self._editor_view()
                self.editor_wave.colours = self._editor_colours()
                self.editor_wave.show(
                    view, selected=self.editor_selected_mark,
                    preserve_state=True)
        self._editor_wave_job = self.after(delay, run)

    def _editor_cancel_wave_refresh(self) -> None:
        job = getattr(self, "_editor_wave_job", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
            self._editor_wave_job = None

    def _editor_refresh_facts(self) -> None:
        """Update the file/duration/join header without touching rows or wave."""
        timeline = self.editor_timeline
        self.editor_drop_summary.configure(text=self._editor_drop_summary_text())
        facts = []
        if timeline.clips:
            facts.append(f"{len(timeline.clips)} file"
                         f"{'s' if len(timeline.clips) != 1 else ''}")
            facts.append(human_duration(timeline.total))
            if timeline.joins:
                facts.append(f"{len(timeline.joins)} join"
                             f"{'s' if len(timeline.joins) != 1 else ''}")
        self.editor_file_facts.configure(text="   ·   ".join(facts))

    def _editor_refresh_rows_only(self) -> None:
        """Update chapter rows, lengths, facts, and caption in place.

        Used as each file finishes probing or while a live scan adjusts cuts:
        existing row widgets are mutated in place instead of torn down, and
        the overview waveform is left alone so nothing flashes or stalls.
        """
        timeline = self.editor_timeline
        self._editor_refresh_facts()
        visible = self._editor_visible_marks()
        view = self._editor_view() if self.editor_expanded else None
        self.editor_chapters.colours = self._editor_colours()
        spot = self._editor_player_spot()
        self.editor_chapters.show_indexed(
            visible, self.editor_selected_mark, self.editor_marks,
            timeline.total, self.editor_split_status,
            self.editor_expanded,
            {i for i, mark in enumerate(self.editor_marks)
             if id(mark) in self.editor_ticked},
            None if view is None else view.envelope,
            [] if view is None else view.pauses,
            spot if spot is not None else self.editor_player.position,
            self.editor_player.playing)
        self._editor_refresh_caption()

    def _editor_read_clips(self) -> None:
        """Read metadata, duration, envelope and pauses for anything not yet read."""
        pending = [c for c in self.editor_timeline.clips
                   if c.envelope is None and not getattr(c, "_reading", False)]
        if not pending:
            self._editor_refresh()
            return
        for clip in pending:
            clip._reading = True
        total_pending = len(pending)
        if not self.busy:
            self.set_status(f"Reading {total_pending} file(s)…")

        def work():
            extracted_cover: Optional[Path] = None
            for done_count, clip in enumerate(pending, start=1):
                if clip not in self.editor_timeline.clips:
                    clip._reading = False
                    continue
                info = probe_media(clip.path)
                envelope = audio_analysis.read_envelope(clip.path)
                pauses = audio_analysis.find_pauses(envelope)
                duration = info.duration or envelope.duration or 0.0
                has_cover = bool(getattr(info, "has_cover", False))
                preview_cover: Optional[Path] = None
                if has_cover and extracted_cover is None:
                    cached = cover_cache_path(clip.path)
                    if cached.exists() and cached.stat().st_size > 0:
                        preview_cover = cached
                    else:
                        preview_cover = extract_cover(clip.path, cached)
                    if preview_cover:
                        extracted_cover = preview_cover

                def apply(clip=clip, info=info, envelope=envelope, pauses=pauses,
                          duration=duration, has_cover=has_cover,
                          preview_cover=preview_cover, done_count=done_count):
                    clip._reading = False
                    if clip not in self.editor_timeline.clips:
                        return
                    clip.info = info
                    clip.has_cover = has_cover
                    clip.envelope = envelope
                    clip.pauses = pauses
                    clip.duration = duration
                    self.editor_timeline.restack()
                    self._editor_sync_file_marks()
                    self._editor_suggest_book_meta()
                    if (preview_cover is not None and self.editor_cover is None
                            and self.tabs.get() == MP3_TAB_NAME):
                        self._editor_arm_cover()
                    if not self.busy and done_count < total_pending:
                        self.set_status(
                            f"Reading files ({done_count}/{total_pending})…")
                    # Update clocks, lengths, and tag titles in place instead of
                    # rebuilding the whole tab on every clip, and coalesce wave
                    # redraws so the user can scroll, listen, and edit freely.
                    self._editor_refresh_rows_only()
                    self._editor_schedule_wave_refresh()
                self.post(apply)

            def done():
                self._editor_cancel_wave_refresh()
                if not self.editor_timeline.clips:
                    return
                total = self.editor_timeline.total
                if not self.busy:
                    self.set_status("Ready.")
                self.log(f"{len(self.editor_timeline.clips)} file(s), "
                         f"{human_duration(total)} in total"
                         + (f", joining at "
                            + ", ".join(advanced_editor.human_clock(j)
                                        for j in self.editor_timeline.joins)
                            if self.editor_timeline.joins else "") + ".", "info")
                self._editor_refresh()
            self.post(done)

        threading.Thread(target=work, daemon=True).start()

    def _editor_clear(self) -> None:
        self._editor_cancel_wave_refresh()
        self.editor_player.stop()
        self.editor_timeline = audio_analysis.Timeline()
        self.editor_marks = []
        self._editor_marks_custom = False
        self.editor_scope = "all"
        self.editor_selected_mark = None
        self.editor_expanded = set()
        self.editor_ticked = set()
        self.editor_last_split = []
        self._editor_split_signature = ()
        self.editor_cover = None
        self._editor_cover_shown = None
        self._mp3_title_is_auto = True
        self._mp3_author_is_auto = True
        self._editor_title_is_auto = True
        self._editor_author_is_auto = True
        self._editor_suggest_book_meta()
        if self.tabs.get() == MP3_TAB_NAME:
            self._editor_arm_cover()
        self.toggle_editor_drop(False)
        self._editor_drop_touched = False
        self.log(f"Cleared {MP3_TAB_NAME}.", "info")
        self._editor_refresh()

    def _editor_move_file(self, delta: int) -> None:
        """Order matters: the files are laid end to end in this order."""
        clips = self.editor_timeline.clips
        index = self.editor_scope if isinstance(self.editor_scope, int) else None
        if index is None or not 0 <= index + delta < len(clips):
            return
        clips[index], clips[index + delta] = clips[index + delta], clips[index]
        self.editor_timeline.restack()
        self.editor_scope = index + delta
        if self._editor_has_custom_cuts():
            self.log("The files were reordered, so the existing cuts no longer "
                     "line up — find chapters again.", "warn")
            self.editor_marks = []
            self._editor_marks_custom = False
            self.editor_selected_mark = None
            self._editor_sync_file_marks()
        else:
            self._editor_sync_file_marks()
        self._editor_refresh()

    # -- Advanced Editor: what is on screen ------------------------------
    def _editor_scope_labels(self) -> list:
        labels = [self.EDITOR_ALL_FILES]
        for index, clip in enumerate(self.editor_timeline.clips):
            labels.append(f"{index + 1}. {elide(clip.name, 40)}")
        return labels

    def _editor_pick_scope(self, label: str) -> None:
        if label == self.EDITOR_ALL_FILES:
            self.editor_scope = "all"
        else:
            for index, clip in enumerate(self.editor_timeline.clips):
                if label == f"{index + 1}. {elide(clip.name, 40)}":
                    self.editor_scope = index
                    break
        self.editor_selected_mark = None
        self._editor_refresh()

    def _editor_view(self):
        """The window the waveform should draw for the current scope."""
        timeline = self.editor_timeline
        if not timeline.clips:
            return None
        if self.editor_scope == "all" or not isinstance(self.editor_scope, int):
            return advanced_editor.View(
                duration=timeline.total, envelope=timeline.envelope(),
                pauses=timeline.pauses(), marks=self.editor_marks,
                joins=timeline.joins,
                names=[c.name for c in timeline.clips], start=0.0)
        index = max(0, min(self.editor_scope, len(timeline.clips) - 1))
        clip = timeline.clips[index]
        return advanced_editor.View(
            duration=clip.duration or (clip.envelope.duration
                                       if clip.envelope else 0.0),
            envelope=clip.envelope,
            pauses=[audio_analysis.Pause(p.start + clip.offset,
                                         p.end + clip.offset)
                    for p in clip.pauses],
            marks=self.editor_marks, joins=[], names=[clip.name],
            start=clip.offset)

    def _editor_visible_marks(self, view=None) -> list:
        """(index, mark) pairs inside the current window."""
        timeline = self.editor_timeline
        if not timeline.clips:
            return []
        if view is not None:
            start, finish = view.start, view.start + view.duration
        elif self.editor_scope == "all" or not isinstance(self.editor_scope, int):
            start, finish = 0.0, timeline.total
        else:
            index = max(0, min(self.editor_scope, len(timeline.clips) - 1))
            clip = timeline.clips[index]
            dur = clip.duration or (clip.envelope.duration if clip.envelope else 0.0)
            start, finish = clip.offset, clip.offset + dur
        return [(i, m) for i, m in enumerate(self.editor_marks)
                if start - 0.01 <= m.time <= finish + 0.01]

    def _editor_add_marks_to_list(self) -> bool:
        """Draw only chapters that are new. False if a full redraw is needed.

        A scan reports its findings as it goes, and the validated set almost
        always just grows -- so the rows already on screen are left alone.
        When validation instead *removes* a mark, the list has changed shape
        and has to be drawn properly.
        """
        visible = self._editor_visible_marks()
        if not self.editor_chapters.can_append(visible):
            return False
        self.editor_chapters.append_indexed(
            visible, self.editor_marks, self.editor_timeline.total)
        self._editor_refresh_caption()
        return True

    def _editor_refresh(self) -> None:
        timeline = self.editor_timeline
        self._editor_refresh_facts()
        labels = self._editor_scope_labels()
        menu_values = labels if timeline.clips else ["— nothing loaded —"]
        menu_state = "normal" if timeline.clips else "disabled"
        if timeline.clips:
            if self.editor_scope == "all":
                wanted_label = self.EDITOR_ALL_FILES
            else:
                index = max(0, min(self.editor_scope, len(timeline.clips) - 1))
                wanted_label = labels[index + 1]
        else:
            wanted_label = "— nothing loaded —"
        if (getattr(self, "_editor_menu_values", None) != menu_values
                or getattr(self, "_editor_menu_state", None) != menu_state):
            self.editor_file_menu.configure(values=menu_values, state=menu_state)
            self._editor_menu_values = list(menu_values)
            self._editor_menu_state = menu_state
        if self.editor_file_menu.get() != wanted_label:
            self.editor_file_menu.set(wanted_label)

        per_file = isinstance(self.editor_scope, int)
        for button in (self.editor_up_button, self.editor_down_button):
            button.configure(state="normal" if per_file else "disabled",
                             text_color=C_TEXT if per_file else C_MUTED)

        view = self._editor_view()
        self.editor_wave.colours = self._editor_colours()
        self.editor_chapters.colours = self._editor_colours()
        self.editor_wave.show(
            view, selected=self.editor_selected_mark,
            preserve_state=view is not None)

        visible = self._editor_visible_marks(view)
        spot = self._editor_player_spot()
        self.editor_chapters.show_indexed(
            visible, self.editor_selected_mark, self.editor_marks,
            timeline.total, self.editor_split_status,
            self.editor_expanded,
            {i for i, mark in enumerate(self.editor_marks)
             if id(mark) in self.editor_ticked},
            None if view is None else view.envelope,
            [] if view is None else view.pauses,
            spot if spot is not None else self.editor_player.position,
            self.editor_player.playing)
        self._editor_refresh_caption(visible=visible)
        self._editor_apply_layout()
        self._refresh_action_buttons()

    # -- Advanced Editor: editing the cuts -------------------------------
    def _editor_sort_marks(self, keep=None) -> None:
        self.editor_marks.sort(key=lambda m: m.time)
        self.editor_selected_mark = (self.editor_marks.index(keep)
                                     if keep in self.editor_marks else None)

    def _editor_add_mark(self, seconds: float) -> None:
        if not self.editor_timeline.clips:
            return
        mark = audio_analysis.Candidate(
            time=max(0.0, seconds), kind="custom", confidence="low",
            named=True, by_hand=True)
        snapped = self._editor_snap(mark.time)
        if snapped is not None:
            mark.time = snapped
        mark.title = ""
        self._editor_marks_custom = True
        self.editor_marks.append(mark)
        self._editor_sort_marks(keep=mark)
        audio_analysis.smart_renumber_after_insert(self.editor_marks, mark)
        clip, local = self.editor_timeline.locate(mark.time)
        where = (f"{advanced_editor.human_clock(mark.time)}"
                 + (f" ({elide(clip.name, 26)} at "
                    f"{advanced_editor.human_clock(local)})" if clip else ""))
        self.log(f"Added a cut at {where}.", "info")
        self._editor_refresh()

    def _editor_move_mark(self, index: int, seconds: float) -> None:
        if index >= len(self.editor_marks):
            return
        mark = self.editor_marks[index]
        mark.from_file = False
        self._editor_marks_custom = True
        mark.time = max(0.0, min(self.editor_timeline.total, seconds))
        snapped = self._editor_snap(mark.time)
        if snapped is not None:
            mark.time = snapped
        self._editor_sort_marks(keep=mark)
        self._editor_refresh()

    def _editor_snap(self, seconds: float) -> Optional[float]:
        """Pull a hand-placed cut into the nearest pause, if one is close.

        Cutting mid-word is never what anyone means, and by eye a pause half a
        second away is easy to miss.
        """
        best, best_gap = None, 1.25
        for pause in self.editor_timeline.pauses():
            if pause.start - best_gap <= seconds <= pause.end + best_gap:
                gap = abs(pause.middle - seconds)
                if gap < best_gap:
                    lead = min(0.4, pause.duration / 3.0)
                    best, best_gap = max(0.0, pause.end - lead), gap
        return best

    def _editor_select_mark(self, index: int) -> None:
        if self.editor_selected_mark == index:
            return
        self.editor_selected_mark = index
        self.editor_wave.selected = index
        self.editor_wave.redraw()
        self.editor_chapters.set_selected(index)

    def _editor_rename_mark(self, index: int, text: str) -> None:
        if index >= len(self.editor_marks):
            return
        mark = self.editor_marks[index]
        old_label = mark.label
        cleaned = text.strip()
        parsed = audio_analysis.parse_chapter_label(cleaned)
        mark.title = cleaned
        mark.kind = "custom"
        mark.named = True
        mark.number = parsed[1] if parsed else None
        mark.label_override = ""
        mark.user_named = bool(cleaned)
        # Keep this row's own key in sync so later diffs don't rebuild the entry
        self.editor_chapters.update_labels_in_place([index], self.editor_marks)
        changed = audio_analysis.smart_renumber_after_rename(
            self.editor_marks, index, old_label, mark.label)
        if changed:
            self.editor_chapters.update_labels_in_place(changed, self.editor_marks)

    def _editor_bulk_rename(self, pattern: str, start: int = 1,
                            keep_special: bool = True,
                            keep_subtitles: bool = False) -> list:
        """Apply a naming pattern like 'Chapter #' across all chapters."""
        if not self.editor_marks:
            return []
        self._editor_marks_custom = True
        labels = audio_analysis.bulk_rename_marks(
            self.editor_marks, pattern, start=start,
            keep_special=keep_special, keep_subtitles=keep_subtitles)
        self.log(f"Renamed {len(labels)} chapter(s) with pattern "
                 f"\"{pattern.strip() or 'Chapter #'}\".", "ok")
        self._editor_refresh()
        return labels

    def _editor_open_bulk_rename(self) -> None:
        """Dark-mode dialog to bulk-rename every chapter from one pattern."""
        if not self.editor_marks:
            return
        dlg = ctk.CTkToplevel(self)
        dlg.title("Rename All Chapters")
        dlg.configure(fg_color=C_BG)
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        card = ctk.CTkFrame(dlg, fg_color=C_PANEL, corner_radius=12)
        card.grid(row=0, column=0, padx=16, pady=16, sticky="nsew")
        card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            card, text="Rename all chapters",
            font=ctk.CTkFont(size=14, weight="bold"), text_color=C_TEXT,
            anchor="w").grid(row=0, column=0, columnspan=2, sticky="w",
                             padx=16, pady=(14, 2))
        ctk.CTkLabel(
            card, text="Use # where the chapter number goes (e.g. Chapter # or Part ##).",
            font=ctk.CTkFont(size=11), text_color=C_MUTED,
            anchor="w").grid(row=1, column=0, columnspan=2, sticky="w",
                             padx=16, pady=(0, 10))

        ctk.CTkLabel(card, text="Pattern", font=ctk.CTkFont(size=12),
                     text_color=C_MUTED, anchor="w"
                     ).grid(row=2, column=0, sticky="w", padx=(16, 10), pady=4)
        pattern_var = ctk.StringVar(value="Chapter #")
        pattern_entry = ctk.CTkEntry(
            card, textvariable=pattern_var, width=250, height=30,
            corner_radius=8, fg_color=C_PANEL2, border_color=C_BORDER,
            text_color=C_TEXT, font=ctk.CTkFont(size=12))
        pattern_entry.grid(row=2, column=1, sticky="ew", padx=(0, 16), pady=4)

        ctk.CTkLabel(card, text="Start at", font=ctk.CTkFont(size=12),
                     text_color=C_MUTED, anchor="w"
                     ).grid(row=3, column=0, sticky="w", padx=(16, 10), pady=4)
        start_var = ctk.StringVar(value="1")
        start_entry = ctk.CTkEntry(
            card, textvariable=start_var, width=80, height=30,
            corner_radius=8, fg_color=C_PANEL2, border_color=C_BORDER,
            text_color=C_TEXT, font=ctk.CTkFont(size=12))
        start_entry.grid(row=3, column=1, sticky="w", padx=(0, 16), pady=4)

        keep_special_var = ctk.BooleanVar(value=True)
        keep_subtitles_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            card, text="Keep Prologue / Epilogue / Interlude names",
            variable=keep_special_var, onvalue=True, offvalue=False,
            checkbox_width=18, checkbox_height=18, corner_radius=5,
            border_width=2, font=ctk.CTkFont(size=12),
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER,
            command=lambda: update_preview()
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=16, pady=(8, 2))
        ctk.CTkCheckBox(
            card, text="Keep existing chapter subtitles",
            variable=keep_subtitles_var, onvalue=True, offvalue=False,
            checkbox_width=18, checkbox_height=18, corner_radius=5,
            border_width=2, font=ctk.CTkFont(size=12),
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER,
            command=lambda: update_preview()
        ).grid(row=5, column=0, columnspan=2, sticky="w", padx=16, pady=(2, 8))

        preview_label = ctk.CTkLabel(
            card, text="", justify="left", wraplength=340,
            font=ctk.CTkFont(family=MONO_FONT, size=11), text_color=C_ACCENT,
            anchor="w")
        preview_label.grid(row=6, column=0, columnspan=2, sticky="ew",
                           padx=16, pady=(2, 12))

        def _parse_start() -> int:
            try:
                return max(0, int(start_var.get().strip()))
            except ValueError:
                return 1

        def update_preview(*_a) -> None:
            sample = [
                audio_analysis.Candidate(
                    time=m.time, kind=m.kind, number=m.number, title=m.title,
                    named=m.named, label_override=m.label_override)
                for m in sorted(self.editor_marks, key=lambda k: k.time)[:4]
            ]
            names = audio_analysis.bulk_rename_marks(
                sample, pattern_var.get(), start=_parse_start(),
                keep_special=bool(keep_special_var.get()),
                keep_subtitles=bool(keep_subtitles_var.get()))
            suffix = "   …" if len(self.editor_marks) > 4 else ""
            preview_label.configure(text="Preview:  " + "  ·  ".join(names) + suffix)

        pattern_entry.bind("<KeyRelease>", update_preview)
        start_entry.bind("<KeyRelease>", update_preview)
        update_preview()

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=7, column=0, columnspan=2, sticky="e",
                  padx=16, pady=(0, 14))

        def apply(_e=None) -> None:
            pat = pattern_var.get()
            st = _parse_start()
            ks = bool(keep_special_var.get())
            ksub = bool(keep_subtitles_var.get())
            dlg.destroy()
            self._editor_bulk_rename(pat, start=st, keep_special=ks,
                                     keep_subtitles=ksub)

        ctk.CTkButton(
            btns, text="Cancel", width=84, height=30, corner_radius=8,
            fg_color=C_PANEL2, hover_color=C_PANEL3, text_color=C_MUTED,
            font=ctk.CTkFont(size=12), command=dlg.destroy
        ).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(
            btns, text="Apply", width=96, height=30, corner_radius=8,
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER, text_color="#ffffff",
            font=ctk.CTkFont(size=12, weight="bold"), command=apply
        ).grid(row=0, column=1)

        dlg.bind("<Return>", apply)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.update_idletasks()
        w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
        x = self.winfo_rootx() + (self.winfo_width() - w) // 2
        y = self.winfo_rooty() + (self.winfo_height() - h) // 2
        dlg.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")
        pattern_entry.focus_set()
        pattern_entry.select_range(0, "end")

    def _editor_delete_mark(self, index: int) -> None:
        if index >= len(self.editor_marks):
            return
        gone = self.editor_marks.pop(index)
        self._editor_marks_custom = True
        self.editor_ticked.discard(id(gone))
        self.editor_expanded = {i if i < index else i - 1
                                for i in self.editor_expanded if i != index}
        audio_analysis.smart_renumber_after_delete(
            self.editor_marks, index, [gone.label])
        self.editor_selected_mark = None
        self.log(f"Removed the cut at "
                 f"{advanced_editor.human_clock(gone.time)}.", "info")
        self._editor_refresh()

    def _editor_scrub(self, seconds: float) -> None:
        clip, local = self.editor_timeline.locate(seconds)
        if clip is None:
            return
        self.editor_wave.set_playhead(seconds)
        self.editor_player.play(clip.path, local, seconds=6.0, lead=0.0)

    def _editor_preview_mark(self, index: int) -> None:
        if index >= len(self.editor_marks):
            return
        mark = self.editor_marks[index]
        clip, local = self.editor_timeline.locate(mark.time)
        if clip is None:
            return
        self.editor_selected_mark = index
        self.editor_wave.set_playhead(mark.time)
        ok, detail = self.editor_player.play(clip.path, local)
        self.log(f"Preview {mark.label}: {detail}", "info" if ok else "warn")

    def _editor_playing(self, playing: bool) -> None:
        if not playing:
            self.editor_wave.set_playhead(None)

    # -- Advanced Editor: the model --------------------------------------
    def _editor_model_chosen(self, name: str) -> None:
        save_settings({"editor_model": name})
        ready, detail = audio_analysis.whisper_ready(APP_DIR, name)
        speed = audio_analysis.WHISPER_MODELS.get(name, (None, 1))[1]
        self.editor_model_menu.configure(
            text_color=C_TEXT if ready else C_WARN)
        # this runs while the window is still being built, before there is a
        # log or a status bar to write to
        if getattr(self, "log_panel", None) is None:
            self._refresh_action_buttons()
            return
        if ready:
            self.set_status(
                f"{name} ready — around {speed:.0f}× faster than listening.")
        else:
            self.log(detail, "warn")
        self._refresh_action_buttons()

    def _editor_remove_word(self, word: str) -> None:
        """Take a word out of the list, built in or not."""
        audio_analysis.set_extra_divisions(
            [w for w in audio_analysis.EXTRA_DIVISIONS if w != word])
        audio_analysis.set_removed_divisions(
            list(audio_analysis.REMOVED_DIVISIONS) + [word])
        self._editor_save_words()
        self.editor_words.refresh()
        self.log(f"No longer listening for \"{word.title()}\".", "info")

    def _editor_save_words(self) -> None:
        save_settings({
            "editor_words": ", ".join(audio_analysis.EXTRA_DIVISIONS),
            "editor_removed_words": ", ".join(audio_analysis.REMOVED_DIVISIONS),
        })

    def _editor_set_words(self, words: list, persist: bool = True) -> None:
        """Teach the finder any words this book uses for its chapters."""
        added = audio_analysis.set_extra_divisions(words)
        if persist:
            self._editor_save_words()
        if getattr(self, "editor_words", None) is not None:
            self.editor_words.refresh()
        if added and getattr(self, "log_panel", None) is not None:
            self.log(f"Also listening for: {', '.join(added)}.", "info")

    def _editor_levels_changed(self, *_args) -> None:
        settings = audio_analysis.LevelSettings(
            normalise=bool(self.editor_fix_levels_var.get()),
            gain_db=float(self.editor_gain_var.get()),
            high_pass=bool(self.editor_highpass_var.get()),
            low_pass=bool(self.editor_lowpass_var.get()),
            compress=bool(self.editor_compress_var.get()),
            fade=bool(self.editor_fade_var.get()))
        if settings.normalise and not self.editor_highpass_var.get():
            settings.high_pass = True
        self.editor_levels = settings
        self.editor_gain_label.configure(text=f"{settings.gain_db:+.1f} dB")
        self.editor_levels_note.configure(text=settings.summary())

    # -- Advanced Editor: finding the chapters ---------------------------
    def _editor_find_chapters(self) -> None:
        timeline = self.editor_timeline
        if not timeline.clips:
            self.log("Drop some .mp3 files into the Advanced Editor first.",
                     "warn")
            return
        if not timeline.ready:
            self.log("Still reading the files — try again in a moment.", "info")
            return
        name = self.editor_model_var.get()
        ready, detail = audio_analysis.whisper_ready(APP_DIR, name)
        if not ready:
            self._editor_offer_model(name, detail)
            return
        scope_note = ("all files as one recording"
                      if self.editor_scope == "all" else "this file only")
        if not self._begin_job(f"Listening ({scope_note})…", "editor_primary"):
            return
        # a determinate bar, because we now know how far along we are
        self._set_indeterminate(False)
        self.set_progress(0.0, "  0.0%")
        self.editor_marks = []
        self._editor_marks_custom = True
        self.editor_selected_mark = None
        self.editor_wave.set_scan(0.0, [])
        self._editor_refresh()
        model = audio_analysis.model_path(APP_DIR, name)
        if self.editor_scope == "all":
            clips = list(timeline.clips)
        else:
            clips = [timeline.clips[self.editor_scope]]
        self._run_job(self._job_find_chapters, clips, model,
                      self.editor_levels.touches_audio,
                      self.editor_scope == "all")

    def _job_find_chapters(self, clips: list, model: Path,
                           measure_levels: bool, whole_set: bool) -> None:
        timeline = self.editor_timeline
        self._log_from_worker(
            f"Transcribing {len(clips)} file(s) with {model.name}.", "info")
        started = time.time()
        listened = 0.0
        total = sum(c.duration or 0.0 for c in clips) or 1.0
        heard: list = []
        state = {"last_ui": 0.0, "last_marks": 0.0}
        from_start = whole_set or (bool(clips) and clips[0].offset <= 0.01)

        for number, clip in enumerate(clips, start=1):
            self.runner.check_cancel()
            self._log_from_worker(
                f"  ({number}/{len(clips)}) {elide(clip.name, 44)}", "info")
            done_before = listened
            clip_length = clip.duration or 1.0

            def report(at: float, text: str, clip=clip, number=number,
                       done_before=done_before, clip_length=clip_length):
                """Called for every segment the transcriber finishes."""
                # Keep what has been heard so far and re-run the real finder
                # over it every so often. Showing raw hits as they arrive was
                # worse than showing nothing: a number spoken in passing --
                # "one of them", "two dogs" -- looks exactly like a chapter
                # until the rising-sequence test has the rest of the book to
                # judge it against, so the list filled up with chapters that
                # were never going to survive.
                heard.append(audio_analysis.Segment(
                    at + clip.offset, at + clip.offset, text))
                now = time.time()
                if now - state["last_marks"] > 2.5:
                    state["last_marks"] = now
                    settled = audio_analysis.find_chapters(
                        list(heard), timeline.pauses(),
                        add_prologue=from_start)
                    self.post(lambda found=settled: self._editor_scan_marks(found))
                if now - state["last_ui"] < 0.12:
                    return                       # ~8 updates a second is plenty
                state["last_ui"] = now
                overall = (done_before + min(at, clip_length)) / total
                speed = (done_before + at) / max(0.001, now - started)
                self.post(lambda f=clip.name, a=at, L=clip_length, o=overall,
                          n=number, sp=speed, spot=at + clip.offset:
                          self._editor_scan_progress(f, a, L, o, n, len(clips),
                                                     sp, spot))

            clip.segments = audio_analysis.transcribe(
                clip.path, model, log=self._log_from_worker,
                should_cancel=lambda: self.runner.cancel_event.is_set(),
                on_progress=report)
            listened += clip.duration or 0.0
            if not clip.segments:
                self._log_from_worker(
                    f"  nothing transcribed from {clip.name}.", "warn")
            elif number == 1 and from_start and len(clips) > 1:
                # When a multi-file book opens with intro music, Whisper often
                # drops Chapter 1 from the first 30s window. Probe the silence
                # pauses before Chapter 2 right after file 1 finishes so
                # Prologue + Chapter 1 appear immediately instead of waiting
                # for the entire book to finish transcribing.
                early = audio_analysis.find_chapters(
                    [audio_analysis.Segment(s.start + clip.offset,
                                            s.end + clip.offset, s.text)
                     for s in clip.segments],
                    timeline.pauses(), add_prologue=True)
                early_num = [m for m in early if m.number is not None]
                if (early_num
                        and 1 < early_num[0].number <= audio_analysis.MAX_GAP_FILL + 1
                        and early_num[0].time >= 5.0):
                    probed, probed_segs = audio_analysis.probe_opening_pauses(
                        timeline, early_num[0].time,
                        range(1, early_num[0].number), model,
                        pauses=timeline.pauses(),
                        should_cancel=lambda: self.runner.cancel_event.is_set())
                    if probed_segs:
                        clip.segments = sorted(
                            [audio_analysis.Segment(s.start - clip.offset,
                                                    s.end - clip.offset, s.text)
                             for s in probed_segs] + list(clip.segments),
                            key=lambda s: s.start)
                        heard = sorted(
                            list(probed_segs) + list(heard),
                            key=lambda s: s.start)
                        settled = audio_analysis.find_chapters(
                            list(heard), timeline.pauses(), add_prologue=True)
                        self.post(lambda found=settled:
                                  self._editor_scan_marks(found))

        seam: list = []
        if whole_set and len(timeline.clips) > 1:
            self.runner.check_cancel()
            self._log_from_worker(
                "Re-reading across each file join, in case a chapter is "
                "announced right on the boundary.", "info")
            seam = audio_analysis.seam_segments(
                timeline, model,
                should_cancel=lambda: self.runner.cancel_event.is_set())
        self.runner.check_cancel()

        spent = max(0.001, time.time() - started)
        self._log_from_worker(
            f"Transcribed {human_duration(listened)} in {human_duration(spent)}"
            f" ({listened / spent:.0f}× realtime).", "info")

        if whole_set:
            segments = timeline.segments() + seam
            pauses = timeline.pauses()
        else:
            clip = clips[0]
            segments = [audio_analysis.Segment(s.start + clip.offset,
                                               s.end + clip.offset, s.text)
                        for s in clip.segments]
            pauses = [audio_analysis.Pause(p.start + clip.offset,
                                           p.end + clip.offset)
                      for p in clip.pauses]
        segments.sort(key=lambda s: s.start)
        marks = audio_analysis.find_chapters(
            segments, pauses, add_prologue=from_start)

        # Where the numbering proves a chapter is missing, read that stretch
        # again on its own. A transcriber reading a whole hour-long file drops
        # short announcements; the same audio read in a shorter window gives
        # them up. On a real 14-hour book this recovered the last three
        # chapters and cost two minutes on top of fifteen.
        if marks:
            self.post(lambda: self.set_status(
                "Listening again where a chapter should be…"))
            recovered = audio_analysis.relisten_for_gaps(
                timeline if whole_set else audio_analysis.Timeline(clips),
                marks, model, log=self._log_from_worker,
                should_cancel=lambda: self.runner.cancel_event.is_set(),
                check_leading=from_start)
            if recovered:
                marks = sorted(marks + recovered, key=lambda k: k.time)
                if from_start:
                    marks = audio_analysis.collapse_opening_to_prologue(marks)
                self._log_from_worker(
                    f"Recovered {len(recovered)} chapter(s) on a second "
                    f"listen.", "ok")

        loudness = None
        if measure_levels and clips:
            loudness = audio_analysis.measure_loudness(clips[0].path)

        def finish():
            self.editor_wave.set_scan(None, [])
            if whole_set:
                if marks:
                    self._editor_marks_custom = True
                    self.editor_marks = self._editor_merge_scan_marks(marks)
                else:
                    self._editor_marks_custom = False
                    self._editor_sync_file_marks()
            else:
                clip = clips[0]
                lo, hi = clip.offset, clip.end
                kept = [m for m in self.editor_marks
                        if not (lo - 0.01 <= m.time <= hi + 0.01)]
                self._editor_marks_custom = True
                merged_local = self._editor_merge_scan_marks(marks, lo=lo, hi=hi)
                self.editor_marks = sorted(kept + merged_local, key=lambda m: m.time)
            if loudness is not None:
                for clip in clips:
                    clip.loudness = loudness
            if (self.editor_selected_mark is not None
                    and self.editor_selected_mark >= len(self.editor_marks)):
                self.editor_selected_mark = None
            self._editor_refresh()
            if marks:
                certain = sum(1 for m in marks if m.confidence == "high")
                self._end_job(f"Found {len(marks)} chapter start(s) — "
                              f"{certain} certain.", "ok")
                for mark in marks:
                    clip, local = timeline.locate(mark.time)
                    where = (f" — {elide(clip.name, 24)} at "
                             f"{advanced_editor.human_clock(local)}"
                             if clip and len(timeline.clips) > 1 else "")
                    self.log(f"  {advanced_editor.human_clock(mark.time)}  "
                             f"[{mark.confidence}] {mark.label}{where}", "info")
                pieces = audio_analysis.build_timeline_pieces(
                    timeline, self.editor_marks)
                crossing = [p for p in pieces if p.crosses_files]
                if crossing:
                    self.log(f"{len(crossing)} chapter(s) run across a file "
                             f"join and will be written as one file each:",
                             "info")
                    for piece in crossing:
                        self.log(f"  {piece.label} — "
                                 f"{len(piece.spans)} pieces joined", "info")
                self.log("Check them on the waveform, then click Build M4B "
                         "Audiobook (or Apply Chapters to M4B for .m4b files).",
                         "info")
            else:
                self._end_job("No chapter openings were recognised.", "warn")
                self.log("The narrator may not announce chapters at all. "
                         "Double-click the waveform to place cuts by hand — "
                         "the darker bands are pauses.", "info")
            if loudness is not None and loudness.known:
                self.log(f"Loudness: {loudness.describe()} — "
                         f"{loudness.verdict()}.", "info")
        self.post(finish)

    def _editor_primary_action(self) -> None:
        """The chapter-finder action next to the model and word picker."""
        if self.busy:
            self.request_cancel()
        elif not self.editor_timeline.clips:
            self._editor_browse()
        else:
            self._editor_find_chapters()

    def _editor_cuts_signature(self) -> tuple:
        """What was split, so a later edit can be told from no edit at all."""
        return tuple((round(mark.time, 2), mark.label)
                     for mark in sorted(self.editor_marks,
                                        key=lambda m: m.time))

    def _editor_split_is_current(self) -> bool:
        """True when the files on disk match the cuts now on screen."""
        return bool(self.editor_last_split) and (
            self._editor_split_signature == self._editor_cuts_signature())

    def _editor_primary_label(self) -> str:
        if self.busy and getattr(self, "_job_button", None) == "editor_primary":
            return self.STOP_LABEL
        if not self.editor_timeline.clips:
            return "Add files…"
        return "Find Chapters"

    def _editor_update_summary(self) -> None:
        """The sidebar's account of what will be built (or what was just split)."""
        clips = self.editor_timeline.clips
        if not clips:
            self.editor_summary.configure(text="")
            return
        custom = self._editor_has_custom_cuts()
        pieces = len(getattr(self, "_editor_planned", []) or []) or len(clips)
        lines = []
        if self._editor_is_m4b_source():
            if custom:
                lines.append(f"{pieces} chapter(s) ready → lossless M4B.")
            else:
                lines.append("Click Find Chapters (or double-click the "
                             "waveform) to mark chapters.")
        elif custom:
            lines.append(f"{pieces} chapter(s) ready → 1 M4B.")
        else:
            n = len(clips)
            lines.append(f"{n} file{'s' if n != 1 else ''} → 1 M4B "
                         f"(one chapter per file).")
        if self.editor_last_split and self._editor_split_is_current():
            lines.append(f"✓ Split into {len(self.editor_last_split)} MP3 file(s).")
        missing = []
        if not self.mp3_title_var.get().strip():
            missing.append("title")
        if not self.mp3_author_var.get().strip():
            missing.append("author")
        if not self._editor_has_cover():
            missing.append("cover art")
        if missing:
            lines.append("Still missing: " + ", ".join(missing) + ".")
        self.editor_summary.configure(text="\n".join(lines))

    def _editor_has_cover(self) -> bool:
        """Cheap: reads what was learned when the files were opened.

        This is called from every redraw, so it must never start a process --
        it used to run ffprobe per file and ate half the main thread while a
        scan was going.
        """
        if self.editor_cover is not None and Path(self.editor_cover).exists():
            return True
        return any(clip.has_cover for clip in self.editor_timeline.clips)

    def _editor_renumber(self) -> None:
        """Keep hand-placed chapters numbered by where they now sit.

        Insert a chapter in the middle and the ones after it should read as
        coming after it. Names that were heard in the audio, or typed by a
        person, are never rewritten -- only the ones this app made up.
        """
        ordered = sorted(self.editor_marks, key=lambda k: k.time)
        for position, mark in enumerate(ordered, start=1):
            if mark.by_hand and not mark.user_named:
                mark.title = f"Chapter {position}"

    #: how tall the cuts list needs to be with a chapter opened out
    EDITOR_LIST_OPEN = 430
    EDITOR_LIST_CLOSED = 268
    EDITOR_WAVE_OPEN = 76
    EDITOR_WAVE_CLOSED = 132

    def toggle_editor_drop(self, collapse: Optional[bool] = None) -> None:
        """Fold the uploader away, leaving its heading and a way back."""
        self.editor_drop_collapsed = (
            (not self.editor_drop_collapsed) if collapse is None
            else bool(collapse))
        if self.editor_drop_collapsed:
            self.editor_drop.grid_remove()
            self.editor_drop_toggle.configure(text="►  ADD FILES")
        else:
            self.editor_drop.grid(row=1, column=0, sticky="ew", padx=10,
                                  pady=(6, 10))
            self.editor_drop_toggle.configure(text="▼  ADD FILES")
        if collapse is None:
            self._editor_drop_touched = True     # a deliberate click

    def toggle_editor_wave(self, collapse: Optional[bool] = None) -> None:
        """Fold the waveform away, leaving its heading and the file picker.

        The picker stays because it says what is being edited, which is worth
        knowing whether or not the shape of it is on screen.
        """
        self.editor_wave_collapsed = (
            (not self.editor_wave_collapsed) if collapse is None
            else bool(collapse))
        if self.editor_wave_collapsed:
            self.editor_wave.grid_remove()
            self.editor_wave_hint.grid_remove()
            self.editor_wave_toggle.configure(text="►  WAVEFORM")
        else:
            self.editor_wave.grid(row=1, column=0, sticky="ew", padx=10,
                                  pady=(6, 10))
            self.editor_wave_hint.grid(row=0, column=1, sticky="w", padx=(8, 0))
            self.editor_wave_toggle.configure(text="▼  WAVEFORM")
            self.editor_wave.redraw(wave_dirty=True)

    def _editor_drop_summary_text(self) -> str:
        clips = self.editor_timeline.clips
        if not clips:
            return ""
        return (f"{len(clips)} file{'s' if len(clips) != 1 else ''} loaded — "
                f"drop more here to add them to the end")

    def _editor_apply_layout(self) -> None:
        """Give the cuts list room when a chapter is opened out.

        Working inside one chapter, the whole-timeline waveform matters less,
        so it gives up height rather than the strip being clipped.
        """
        open_ = bool(self.editor_expanded)
        wanted = (self.EDITOR_WAVE_OPEN if open_
                  else self.EDITOR_WAVE_CLOSED)
        if self.editor_wave.HEIGHT != wanted:
            self.editor_wave.HEIGHT = wanted
            self.editor_wave.canvas.configure(
                height=wanted + self.editor_wave.RULER)
            # no sense rendering a waveform that is folded away; unfolding
            # redraws it
            if not getattr(self, "editor_wave_collapsed", False):
                self.editor_wave.redraw(wave_dirty=True)
        if getattr(self, "_editor_layout_open", None) != open_:
            self._editor_layout_open = open_
            self.tab_editor.grid_rowconfigure(
                4, weight=1,
                minsize=self.EDITOR_LIST_OPEN if open_ else self.EDITOR_LIST_CLOSED)

    def _editor_tick_chapter(self, index: int) -> None:
        """Tick a chapter for combining with its neighbours.

        Deliberately does not redraw the list: rebuilding thirty rows made the
        whole panel flash and stall on every click. The tick box has already
        drawn itself, so only the Combine button needs an answer.

        Ticks are remembered by the mark itself rather than its position, so
        adding or removing a cut cannot silently re-point them at a different
        chapter.
        """
        if index >= len(self.editor_marks):
            return
        mark = id(self.editor_marks[index])
        if mark in self.editor_ticked:
            self.editor_ticked.discard(mark)
        else:
            self.editor_ticked.add(mark)
        self.editor_chapters.set_ticked(index, mark in self.editor_ticked)
        self._editor_refresh_combine()

    def _editor_ticked_marks(self) -> list:
        """The ticked chapters that still exist, in timeline order."""
        live = {id(mark): mark for mark in self.editor_marks}
        self.editor_ticked &= set(live)
        return sorted((live[key] for key in self.editor_ticked),
                      key=lambda k: k.time)

    def _editor_refresh_combine(self) -> None:
        """Show the Combine button exactly when it would do something."""
        ticked = len(self._editor_ticked_marks())
        if ticked >= 2:
            self.editor_combine_button.configure(text=f"Combine {ticked}")
            self.editor_combine_button.grid()
        else:
            self.editor_combine_button.grid_remove()

    def _editor_combine_ticked(self) -> None:
        """Put ticked chapters back together into one.

        Combining is really the removal of the cuts between them: the finder
        heard a chapter opening where there was none, so the boundary goes and
        the audio either side becomes one chapter again. The earliest one's
        name is kept, because that is where the combined chapter now starts.
        """
        chosen = self._editor_ticked_marks()
        if len(chosen) < 2:
            self.log("Tick two or more chapters to combine them.", "warn")
            return
        ordered = sorted(self.editor_marks, key=lambda k: k.time)
        positions = [ordered.index(mark) for mark in chosen]
        if positions != list(range(positions[0], positions[0] + len(positions))):
            self.log("Only chapters next to each other can be combined — "
                     "there is another chapter in between.", "warn")
            return
        keep, dropped = chosen[0], chosen[1:]
        dropped_labels = [m.label for m in dropped]
        for mark in dropped:
            self.editor_marks.remove(mark)
        self._editor_marks_custom = True
        self.editor_ticked = set()
        self.editor_selected_mark = None
        self.editor_expanded = set()
        audio_analysis.smart_renumber_after_delete(
            self.editor_marks, positions[0] + 1, dropped_labels)
        self.log(f"Combined {len(chosen)} chapters into "
                 f"\"{keep.label}\" — removed {len(dropped)} cut(s).", "ok")
        self._editor_refresh()

    def _editor_toggle_chapter(self, index: int) -> None:
        """Open or close a chapter's own waveform. Does not start playback."""
        if index in self.editor_expanded:
            self.editor_expanded.discard(index)
        else:
            self.editor_expanded.add(index)
            self.editor_selected_mark = index
            # park the playhead at the chapter's start, ready to scrub
            if index < len(self.editor_marks):
                self._editor_seek_chapter(index, self.editor_marks[index].time,
                                          refresh=False)
        self._editor_refresh()

    def _editor_chapter_bounds(self, index: int) -> tuple:
        marks = sorted(self.editor_marks, key=lambda k: k.time)
        if index >= len(self.editor_marks):
            return (0.0, self.editor_timeline.total)
        mark = self.editor_marks[index]
        spot = marks.index(mark)
        end = (marks[spot + 1].time if spot + 1 < len(marks)
               else self.editor_timeline.total)
        return (mark.time, end)

    def _editor_seek_chapter(self, index: int, spot: float,
                             refresh: bool = True) -> None:
        """Move the playhead inside a chapter without playing."""
        clip, local = self.editor_timeline.locate(spot)
        if clip is None:
            return
        was_playing = self.editor_player.playing
        start, end = self._editor_chapter_bounds(index)
        _clip_end, end_local = self.editor_timeline.locate(min(end, clip.end))
        self.editor_player.seek(clip.path, local,
                               limit=end_local if _clip_end is clip else None)
        self._editor_playhead_spot = spot
        if was_playing:
            self.editor_player.resume()
            self._editor_start_ticking()
        if refresh:
            self._editor_refresh_strip(index)

    def _editor_toggle_chapter_play(self, index: int) -> None:
        if self.editor_player.playing:
            self.editor_player.pause()
            self._editor_stop_ticking()
            self._editor_refresh_strip(index)
            return
        if self.editor_player.source is None:
            self._editor_seek_chapter(index, self._editor_chapter_bounds(index)[0],
                                      refresh=False)
        ok, detail = self.editor_player.resume()
        if not ok:
            self.log(f"Could not play that: {detail}", "warn")
            return
        self._editor_start_ticking()
        self._editor_refresh_strip(index)

    def _editor_start_ticking(self) -> None:
        """Follow the playhead while something is playing."""
        self._editor_stop_ticking()

        def tick():
            self._editor_tick = None
            if not self.editor_expanded:
                return
            for index in list(self.editor_expanded):
                self._editor_refresh_strip(index)
            spot = self._editor_player_spot()
            if spot is not None:
                self.editor_wave.set_playhead(spot)
            if self.editor_player.playing:
                self._editor_tick = self.after(120, tick)
            else:
                self.editor_wave.set_playhead(None)
        self._editor_tick = self.after(120, tick)

    def _editor_stop_ticking(self) -> None:
        if self._editor_tick is not None:
            try:
                self.after_cancel(self._editor_tick)
            except Exception:
                pass
            self._editor_tick = None

    def _editor_player_spot(self) -> Optional[float]:
        """The playhead, converted back to a position on the timeline."""
        source = self.editor_player.source
        if source is None:
            return None
        for clip in self.editor_timeline.clips:
            if clip.path == source:
                return clip.offset + self.editor_player.position
        return None

    def _editor_refresh_strip(self, index: int) -> None:
        """Update one open strip in place, without rebuilding the list."""
        strip = self.editor_chapters.strips.get(index)
        if strip is None:
            return
        start, end = self._editor_chapter_bounds(index)
        spot = self._editor_player_spot()
        strip.show(strip._envelope, strip._pauses, start,
                   max(0.5, end - start),
                   spot if spot is not None else start,
                   self.editor_player.playing)

    def _editor_split_here(self, index: int, spot: float) -> None:
        """Add a cut at the playhead, from inside a chapter."""
        start, end = self._editor_chapter_bounds(index)
        if not (start + 1.0 <= spot <= end - 1.0):
            self.log("That is too close to the chapter's own edges to split "
                     "there.", "warn")
            return
        self._editor_add_mark(spot)
        self.log(f"Split {self.editor_marks[index].label if index < len(self.editor_marks) else 'chapter'} "
                 f"at {advanced_editor.human_clock(spot)}.", "ok")

    def _editor_split_step(self, number: int, count: int, label: str,
                           state: str, duration: Optional[float] = None,
                           path: Optional[Path] = None) -> None:
        """Which chapter is being written, and how it went."""
        index = number - 1
        if index < len(self.editor_marks):
            self.editor_split_status[index] = state
        if state == "working":
            self.set_status(f"Writing chapter {number} of {count} — "
                            f"{elide(label, 34)}")
        elif state == "done":
            self.set_progress(number / max(1, count),
                              f"{number / max(1, count) * 100:5.1f}%")
            if path is not None and duration is not None:
                self._editor_split_durations[str(path)] = duration
        # Change the one row that moved. Redrawing the list for each chapter
        # made the whole panel flash and the window stall for the length of
        # the split; the full redraw happens once, when it is finished.
        if index < len(self.editor_marks):
            confidence = self.editor_marks[index].confidence
            if not self.editor_chapters.update_status(index, state, confidence):
                self._editor_request_refresh()

    def _editor_scan_progress(self, filename: str, at: float, length: float,
                              overall: float, number: int, count: int,
                              speed: float, spot: float) -> None:
        """Where the listening has reached. Runs on the UI thread."""
        self.set_progress(overall, f"{overall * 100:5.1f}%")
        self.set_status(
            f"Listening to {elide(filename, 30)} — "
            f"{advanced_editor.human_clock(at)} of "
            f"{advanced_editor.human_clock(length)}"
            + (f"   ·   file {number} of {count}" if count > 1 else "")
            + f"   ·   {speed:.0f}× realtime")
        self.editor_wave.set_scan(spot)

    def _editor_refresh_caption(self, visible: Optional[list] = None) -> None:
        """The counts above the list, without touching the rows."""
        timeline = self.editor_timeline
        total_marks = len(self.editor_marks)
        planned = (audio_analysis.build_timeline_pieces(
            timeline, self.editor_marks) if total_marks else [])
        self._editor_planned = planned
        pieces = len(planned)
        crossing = sum(1 for piece in planned if piece.crosses_files)
        if total_marks and not self._editor_has_custom_cuts():
            n = len(timeline.clips)
            caption = (f"CHAPTERS   ({n} file{'s' if n != 1 else ''} — "
                       f"one chapter per file)")
        else:
            caption = "CHAPTER CUTS"
            if total_marks:
                caption += (f"   ({total_marks} cuts → {pieces} chapter"
                            f"{'s' if pieces != 1 else ''}")
                if crossing:
                    caption += f", {crossing} joined across files"
                caption += ")"
        if total_marks and isinstance(self.editor_scope, int):
            vis = visible if visible is not None else self._editor_visible_marks()
            if len(vis) != total_marks:
                caption += f"   showing {len(vis)} in this file"
        self.editor_list_caption.configure(text=caption)
        self._editor_caption_text = caption
        can_rename_all = bool(total_marks)
        self.editor_rename_all_button.configure(
            state="normal" if can_rename_all else "disabled",
            text_color=C_TEXT if can_rename_all else C_MUTED)
        self.editor_primary.configure(text=self._editor_primary_label())
        self._editor_update_summary()
        self._editor_refresh_combine()
        self._editor_refresh_m4b_action()

    def _editor_request_refresh(self, delay: int = 250) -> None:
        """Redraw soon, and only once however often this is called.

        A scan reports several chapters a second; rebuilding the whole tab for
        each one is what made it stutter.
        """
        if getattr(self, "_editor_refresh_job", None) is not None:
            return
        def run():
            self._editor_refresh_job = None
            self._editor_refresh_rows_only()
        self._editor_refresh_job = self.after(delay, run)

    def _editor_merge_scan_marks(self, found: list,
                                 lo: Optional[float] = None,
                                 hi: Optional[float] = None) -> list:
        """Merge newly found scan marks with edits the user already made live.

        Preserves hand-typed chapter renames, hand-placed cuts, and the
        expanded/selected/ticked chapters so working on earlier chapters while
        later files are still transcribing never loses edits or closes strips.
        """
        existing = list(self.editor_marks)
        if lo is not None and hi is not None:
            scoped = [m for m in existing if lo - 0.01 <= m.time <= hi + 0.01]
        else:
            scoped = existing
        merged = list(found)

        # Carry over any user-typed rename to its matching scanned chapter.
        for old in scoped:
            if not getattr(old, "user_named", False):
                continue
            match = min(
                (m for m in merged if abs(m.time - old.time) <= 3.0),
                key=lambda m: abs(m.time - old.time),
                default=None,
            )
            if match is not None:
                match.title = old.title
                match.kind = old.kind
                match.named = old.named
                match.number = old.number
                match.label_override = old.label_override
                match.user_named = True

        # Keep hand-placed cuts that the user added while scanning.
        for old in scoped:
            if not getattr(old, "by_hand", False):
                continue
            if not any(abs(m.time - old.time) <= 1.5 for m in merged):
                merged.append(old)

        merged.sort(key=lambda m: m.time)

        # Remap expanded, selected, and ticked indices to the merged list.
        def _remap_index(old_idx: int) -> Optional[int]:
            if not (0 <= old_idx < len(existing)):
                return None
            target = existing[old_idx]
            best = min(
                ((i, m) for i, m in enumerate(merged)
                 if abs(m.time - target.time) <= 3.0),
                key=lambda pair: abs(pair[1].time - target.time),
                default=None,
            )
            return best[0] if best is not None else None

        if lo is None and hi is None:
            if self.editor_expanded:
                self.editor_expanded = {
                    ni for oi in self.editor_expanded
                    if (ni := _remap_index(oi)) is not None
                }
            if self.editor_selected_mark is not None:
                self.editor_selected_mark = _remap_index(self.editor_selected_mark)
            if self.editor_ticked:
                remapped_ticks = set()
                for oi, old in enumerate(existing):
                    if id(old) in self.editor_ticked:
                        ni = _remap_index(oi)
                        if ni is not None:
                            remapped_ticks.add(id(merged[ni]))
                self.editor_ticked = remapped_ticks
        return merged

    def _editor_scan_marks(self, found: list) -> None:
        """Show the chapters that have survived validation so far.

        Merges live findings with any edits the user has already made to
        earlier chapters, and updates the list in place so scrolling, audio
        playback, and editing stay smooth throughout the scan.
        """
        before = {round(k.time, 1) for k in self.editor_marks}
        merged = self._editor_merge_scan_marks(found)
        self.editor_marks = merged
        if self.editor_wave.loaded is not None:
            self.editor_wave.loaded.marks = merged
        self.editor_wave.set_scan(self.editor_wave._scanned_to,
                                  [k.time for k in merged])
        for mark in merged:
            if round(mark.time, 1) not in before:
                self.log(f"  {advanced_editor.human_clock(mark.time)}  "
                         f"{mark.label}", "ok")
        # add the new chapters to the list; if validation changed an earlier
        # row, update existing rows in place instead of flashing the whole tab
        if not self._editor_add_marks_to_list():
            self._editor_request_refresh()

    def _editor_offer_model(self, name: str, detail: str) -> None:
        if audio_analysis.tool("whisper-cli") is None:
            if IS_WINDOWS:
                messagebox.showinfo(
                    APP_NAME,
                    "Finding chapters by ear needs whisper-cli.exe, which is "
                    "missing from the app's tools folder.\n\nReinstall "
                    "Audiobook Toolkit to restore it.")
                self.log("whisper-cli.exe is missing from the app's tools folder.",
                         "warn")
                return
            messagebox.showinfo(
                APP_NAME,
                "Finding chapters by ear needs whisper-cpp, which is not "
                "installed.\n\nInstall it in Terminal with:\n\n"
                "    brew install whisper-cpp\n\n"
                "Then choose Find Chapters again.")
            self.log("whisper-cli is missing — run: brew install whisper-cpp",
                     "warn")
            return
        size = {"tiny.en": "about 75 MB", "base.en": "about 148 MB",
                "small.en": "about 488 MB"}.get(name, "a few hundred MB")
        if not messagebox.askyesno(
                APP_NAME,
                f"The {name} listening model has not been downloaded yet "
                f"({size}).\n\nDownload it now? It is kept in the app's "
                f".models folder and only needs fetching once."):
            return
        if not self._begin_job(f"Downloading the {name} model…"):
            return
        self._set_indeterminate(True)
        self._run_job(self._job_fetch_model, name)

    def _job_fetch_model(self, name: str) -> None:
        target = audio_analysis.model_path(APP_DIR, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        url = ("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
               + target.name)
        partial = target.with_suffix(".part")
        self._log_from_worker(f"Fetching {target.name}…", "info")
        code, _out = self.runner.run(
            ["curl", "-L", "--fail", "--silent", "--show-error",
             "-o", str(partial), url])
        if code != 0 or not partial.is_file() or partial.stat().st_size < 1_000_000:
            partial.unlink(missing_ok=True)
            self.post(lambda: self._end_job(
                "The model could not be downloaded.", "err"))
            return
        partial.replace(target)
        size = target.stat().st_size / 1e6
        self.post(lambda: (
            self._end_job(f"Downloaded {target.name} ({size:.0f} MB).", "ok"),
            self._editor_model_chosen(name)))

    # -- MP3 -> M4B: splitting into loose chapter MP3s --------------------
    def _editor_split(self) -> None:
        if not self.editor_timeline.clips:
            self.log(f"Drop some .mp3 files into {MP3_TAB_NAME} first.", "warn")
            return
        if not self.editor_marks:
            self.log("There are no chapter cuts to split on yet.", "warn")
            return
        if not self._begin_job("Splitting into chapters…", "editor_split_button"):
            return
        self._set_indeterminate(False)
        self.set_progress(0.0, "  0.0%")
        self.editor_split_status = {}
        self.editor_last_split = []
        self._editor_split_signature = ()
        self._editor_refresh()
        self._run_job(self._job_split, list(self.editor_marks),
                      self.editor_levels)

    def _job_split(self, marks: list, levels) -> None:
        timeline = self.editor_timeline
        pieces = audio_analysis.build_timeline_pieces(timeline, marks)
        if not pieces:
            self.post(lambda: self._end_job("Nothing to split.", "warn"))
            return
        stem = sanitize_filename(timeline.clips[0].path.stem)
        folder_name = f"{stem} chapters"
        staging = fresh_staging() / folder_name
        parts_dir = staging / ".parts"
        staging.mkdir(parents=True, exist_ok=True)
        parts_dir.mkdir(parents=True, exist_ok=True)

        crossing = [p for p in pieces if p.crosses_files]
        self._log_from_worker(
            f"Writing {len(pieces)} chapter file(s). {levels.summary()}."
            + (f" {len(crossing)} of them span a file join and are joined back "
               f"into one file." if crossing else ""), "info")

        measured = None
        if levels.normalise:
            measured = timeline.clips[0].loudness
            if measured is None or not measured.known:
                self._log_from_worker("Measuring loudness first…", "info")
                measured = audio_analysis.measure_loudness(
                    timeline.clips[0].path)
                self.runner.check_cancel()

        # a stream copy can only join parts that share a codec and layout
        can_copy = audio_analysis.shapes_match(
            [c.path for c in timeline.clips])
        if crossing and not can_copy:
            self._log_from_worker(
                "The files do not share the same codec and sample rate, so "
                "chapters that span a join have to be re-encoded.", "warn")

        written = []
        for number, piece in enumerate(pieces, start=1):
            self.runner.check_cancel()
            self._prog_base = (number - 1) / len(pieces)
            self._prog_span = 1 / len(pieces)
            self.post(lambda n=number, c=len(pieces), lbl=piece.label:
                      self._editor_split_step(n, c, lbl, "working"))
            filename = (f"{piece.index:02d} - "
                        f"{sanitize_filename(piece.label)[:60]}.mp3")
            destination = staging / filename
            chain = audio_analysis.level_filter(levels, measured,
                                                piece.duration)
            if len(piece.spans) == 1:
                command = audio_analysis.span_command(
                    piece.spans[0], destination, chain,
                    title=piece.label, track=piece.index)
                code, _out = self.runner.run(
                    command, total=piece.duration or 0.0)
                ok = code == 0 and destination.is_file()
            else:
                ok = self._write_joined_piece(
                    piece, destination, parts_dir, chain, can_copy)
            if not ok:
                self._log_from_worker(f"Could not write {filename}.", "err")
                self.post(lambda n=number, c=len(pieces), lbl=piece.label:
                          self._editor_split_step(n, c, lbl, "failed"))
                continue
            written.append(destination)
            self.post(lambda n=number, c=len(pieces), lbl=piece.label,
                      d=piece.duration, path=destination:
                      self._editor_split_step(n, c, lbl, "done", d, path))
            note = (f"  {filename}  ({human_duration(piece.duration)})"
                    + (f"  ← joined from {len(piece.spans)} files"
                       if piece.crosses_files else ""))
            self._log_from_worker(note, "ok")

        shutil.rmtree(parts_dir, ignore_errors=True)
        if not written:
            self.post(lambda: self._end_job("No chapter files were written.",
                                            "err"))
            return

        final_folder = unique_path(OUTPUT_DIR / folder_name)
        final_folder.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging), str(final_folder))
        results = sorted(final_folder.glob("*.mp3"),
                         key=lambda p: natural_key(p.name))
        shutil.rmtree(staging_root(), ignore_errors=True)

        lengths = {}
        for piece, path in zip(pieces, results):
            lengths[str(path)] = piece.duration

        def finish():
            self.editor_last_split = results
            self._editor_split_signature = self._editor_cuts_signature()
            self._editor_split_durations = lengths
            self.set_progress(1.0, "100.0%")
            self._end_job(f"Split into {len(results)} file(s) in "
                          f"{final_folder.name}.", "ok")
            self.log(f"Saved to {display_path(final_folder)}", "ok")
            self._editor_refresh()
        self.post(finish)

    def _write_joined_piece(self, piece, destination: Path, parts_dir: Path,
                            chain: str, can_copy: bool) -> bool:
        """A chapter that runs across a file join, written as one file.

        Each side is cut out first and the pieces are then concatenated, so the
        listener never hears the seam and the chapter arrives whole.
        """
        parts = []
        for number, span in enumerate(piece.spans, start=1):
            part = parts_dir / f"{piece.index:02d}-{number:02d}.mp3"
            # filter on the join, not on each fragment, so a fade or a
            # normalisation applies to the finished chapter
            code, _out = self.runner.run(
                audio_analysis.span_command(span, part, ""),
                total=span.duration or 0.0, echo=number == 1)
            if code != 0 or not part.is_file():
                return False
            parts.append(part)
        listing = parts_dir / f"{piece.index:02d}-join.txt"
        command = audio_analysis.concat_command(
            parts, listing, destination,
            reencode=bool(chain) or not can_copy)
        if chain:
            command = command[:-1] + ["-af", chain, command[-1]]
        code, _out = self.runner.run(command, total=piece.duration or 0.0)
        if code != 0 or not destination.is_file():
            return False
        # the title belongs on the finished chapter
        self.runner.run(
            [audio_analysis.tool("ffmpeg") or "ffmpeg", "-y", "-v", "error",
             "-i", str(destination), "-map", "0:a:0", "-vn", "-c:a", "copy",
             "-metadata", f"title={piece.label}",
             "-metadata", f"track={piece.index}",
             str(destination.with_suffix(".tagged.mp3"))], echo=False)
        tagged = destination.with_suffix(".tagged.mp3")
        if tagged.is_file():
            tagged.replace(destination)
        return True

    def _editor_is_m4b_source(self) -> bool:
        """True when every loaded editor clip is already an M4B/M4A container."""
        clips = self.editor_timeline.clips
        return bool(clips) and all(
            c.path.suffix.lower() in M4B_EXTS for c in clips)

    def _editor_refresh_m4b_action(self, enabled: Optional[bool] = None) -> None:
        """Swap between Build M4B Audiobook (MP3/other) and Apply Chapters to M4B (.m4b)."""
        apply_btn = getattr(self, "editor_apply_m4b_button", None)
        build_btn = getattr(self, "mp3_button", None)
        split_btn = getattr(self, "editor_split_button", None)
        if enabled is None:
            enabled = not self.busy
        stopper = None if enabled else getattr(self, "_job_button", None)
        is_m4b = self._editor_is_m4b_source()

        if apply_btn is not None:
            if is_m4b or stopper == "editor_apply_m4b_button":
                apply_btn.grid()
                if stopper != "editor_apply_m4b_button":
                    can_apply = enabled and self._editor_has_custom_cuts()
                    apply_btn.configure(
                        state="normal" if can_apply else "disabled",
                        text_color="#ffffff" if can_apply else C_MUTED)
            else:
                apply_btn.grid_remove()

        if build_btn is not None:
            if is_m4b and stopper != "mp3_button":
                build_btn.grid_remove()
            else:
                build_btn.grid()

        if split_btn is not None:
            if is_m4b and stopper != "editor_split_button":
                split_btn.grid_remove()
            else:
                split_btn.grid()
                if stopper != "editor_split_button":
                    can_split = enabled and self._editor_has_custom_cuts()
                    split_btn.configure(
                        state="normal" if can_split else "disabled",
                        text_color=C_TEXT if can_split else C_MUTED)

    def _editor_apply_chapters_to_m4b(self) -> None:
        """Write the current chapter marks straight into a lossless .m4b copy.

        Skips splitting and re-encoding through MP3 -> M4B when the loaded
        audiobook is already AAC inside .m4b/.m4a.
        """
        clips = list(self.editor_timeline.clips)
        if not clips or not self._editor_is_m4b_source():
            messagebox.showinfo(
                APP_NAME, "Load an .m4b or .m4a audiobook first.")
            return
        if not self.editor_marks:
            messagebox.showinfo(
                APP_NAME,
                "Find chapters (or double-click the waveform to add cuts) "
                "before writing them to the M4B.")
            return
        if not FFMPEG:
            messagebox.showerror(APP_NAME, "ffmpeg was not found.")
            return
        pieces = audio_analysis.build_timeline_pieces(
            self.editor_timeline, self.editor_marks)
        if not pieces:
            return
        total_size = 0
        for clip in clips:
            try:
                total_size += clip.path.stat().st_size
            except OSError:
                pass
        problem = self._space_problem(
            total_size, OUTPUT_DIR, same_disk_factor=2.0,
            reason="the chaptered audiobook plus temporary tagging space")
        if problem:
            messagebox.showerror(APP_NAME, f"Not enough disk space.\n\n{problem}")
            self.log(f"Apply chapters refused — {problem}", "err")
            return
        title = (self.mp3_title_var.get().strip()
                 or sanitize_filename(clips[0].path.stem))
        author = self.mp3_author_var.get().strip()
        cover = (self.editor_cover
                 if self.editor_cover and Path(self.editor_cover).exists()
                 else None)
        if not self._begin_job(
                f"Writing {len(pieces)} chapters losslessly into {title}.m4b…",
                "editor_apply_m4b_button"):
            return
        self.log(f"── Lossless chapters → “{title}.m4b” "
                 f"({len(pieces)} chapters, stream copy) ──", "head")
        self._run_job(self._job_editor_apply_m4b, clips, pieces, title, author,
                      cover)

    def _job_editor_apply_m4b(self, clips: list, pieces: list, title: str,
                              author: str, cover: Optional[Path]) -> None:
        total = sum(c.duration for c in clips)
        first_info = probe_media(clips[0].path)
        parts = []
        for piece in pieces:
            # The final piece leaves end=None ("to the end of the timeline").
            length = (piece.duration if piece.duration is not None
                      else max(0.0, total - piece.start))
            if length > 0:
                parts.append((piece.label, length))
        meta_file = TEMP_DIR / "editor_m4b_chapters.txt"
        list_file: Optional[Path] = None
        chapters = write_chapter_metadata(
            meta_file, parts, title=title,
            author=author or first_info.author,
            album=first_info.album or title)
        self._log_from_worker(
            f"Chapter map: {chapters} chapters over {human_duration(total)}",
            "info")
        output = self._resolve_output(title, ".m4b")
        build = fresh_staging()
        assembling = build / output.name
        self._partial_output = assembling

        if len(clips) == 1:
            cmd = [FFMPEG, "-y", "-i", str(clips[0].path), "-i", str(meta_file),
                   "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1",
                   "-c:a", "copy", "-movflags", "+faststart", str(assembling)]
        else:
            list_file = TEMP_DIR / "editor_m4b_concat.txt"
            write_concat_list(list_file, [c.path for c in clips])
            cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0",
                   "-i", str(list_file), "-i", str(meta_file),
                   "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1",
                   "-c:a", "copy", "-movflags", "+faststart", str(assembling)]
        code, output_text = self.runner.run(cmd, total=total)
        if code != 0 or not assembling.is_file():
            for line in output_text.strip().splitlines()[-8:]:
                self._log_from_worker(f"    {line}", "err")
            self._partial_output = None
            self._cleanup(meta_file)
            self._cleanup(list_file)
            shutil.rmtree(build, ignore_errors=True)
            self.post(lambda: self._end_job(
                f"Writing chapters failed (exit code {code}) — see the log.",
                "err"))
            return

        self._tag_m4b(assembling, title, clips[0].path, cover=cover,
                      author=author)
        output = publish(assembling, output)
        self._partial_output = None
        self._cleanup(meta_file)
        self._cleanup(list_file)
        shutil.rmtree(build, ignore_errors=True)
        result = probe_media(output)
        self._log_from_worker(
            f"✓ {output.name}  —  {human_duration(result.duration)}, "
            f"{result.chapters} chapters (lossless), {human_size(result.size)}",
            "ok")
        self.post(lambda: (
            self.set_progress(1.0, "100.0%"),
            self._end_job(
                f"Saved {output.name} with {result.chapters} chapters "
                f"(lossless) in {OUTPUT_DIR.name}/", "ok")))

    # -- shared helpers for the per-tab controls in the sidebar ----------
    def _sidebar_checkbox(self, parent, text: str, variable, row: int) -> None:
        ctk.CTkCheckBox(parent, text=text, variable=variable, checkbox_width=17,
                        checkbox_height=17, corner_radius=5, fg_color=C_ACCENT,
                        hover_color=C_ACCENT_HOVER, border_color=C_BORDER,
                        font=ctk.CTkFont(size=11),
                        text_color=C_MUTED).grid(row=row, column=0, sticky="w",
                                                 pady=(0, 5))

    def _sidebar_action(self, parent, text: str, command: Callable, row: int,
                        primary: bool = True):
        """An action button matched to the destination controls around it."""
        if primary:
            button = ctk.CTkButton(parent, text=text, height=34, corner_radius=8,
                                   fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER,
                                   text_color="#ffffff",
                                   font=ctk.CTkFont(size=12, weight="bold"),
                                   command=command)
        else:
            # same treatment as the drop box's "Select folder"
            button = ctk.CTkButton(parent, text=text, height=32, corner_radius=8,
                                   fg_color=C_PANEL3, hover_color=C_BORDER,
                                   text_color=C_TEXT, border_width=0,
                                   font=ctk.CTkFont(size=12), command=command)
        button.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        self._remember_resting(button)
        return button

    # -- Batch AAX Converter ---------------------------------------------
    def _build_aax_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)

        # Only .aax files are encrypted, so this belongs to this tab alone.
        activation = ctk.CTkFrame(parent, fg_color=C_PANEL, corner_radius=12)
        activation.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        activation.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(activation, text="ACTIVATION BYTES",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=C_MUTED).grid(row=0, column=0, sticky="w",
                                              padx=(14, 10), pady=11)
        # Plain text until its edit mark is clicked: a stray keystroke here
        # would break every conversion with a confusing decryption error.
        saved = str(load_settings().get("activation_bytes") or "").strip().lower()
        self.activation_var = ctk.StringVar(
            value=saved if re.fullmatch(r"[0-9a-f]{8}", saved)
            else DEFAULT_ACTIVATION_BYTES)
        self.activation_field = InlineEdit(
            activation, self.activation_var,
            ctk.CTkFont(family=MONO_FONT, size=13),
            placeholder="click ✎ to set",
            validator=self._activation_problem,
            on_state_change=self._activation_state_changed,
            entry_width=96)
        self.activation_field.grid(row=0, column=1, sticky="w", pady=11)
        # aliases, so the rest of the app and the tests have names to hold on to
        self.activation_entry = self.activation_field.entry
        self.activation_edit_button = self.activation_field.icon_button

        self.activation_save_button = ctk.CTkButton(
            activation, text="Save", width=62, height=28, corner_radius=8,
            fg_color=C_ACCENT, hover_color=C_ACCENT_HOVER, text_color="#ffffff",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self.save_activation)

        self.activation_hint = ctk.CTkLabel(
            activation, text="8 hex characters, specific to the Audible account "
                             "the files came from",
            anchor="w", font=ctk.CTkFont(size=11), text_color=C_MUTED)
        self.activation_hint.grid(row=0, column=3, sticky="w",
                                  padx=(12, 14), pady=11)

        self.aax_drop = DropZone(
            parent,
            "Drop .aax / .aaxc audiobooks or a folder here",
            "Lossless → .m4b   ·   chapters kept   ·   artwork re-injected   ·   "
            ".aaxc uses its sibling .voucher file",
            on_files=lambda paths: self._add_to(self.aax_queue, paths, AAX_TAB_NAME),
            on_browse=lambda: self._browse_files(self.aax_queue, "AAX audiobooks",
                                                 sorted(AAX_EXTS | AAXC_EXTS)),
            on_browse_folder=lambda: self._browse_folder(self.aax_queue))
        self.aax_drop.grid(row=1, column=0, sticky="ew", pady=(0, 10))

        self.aax_queue = QueuePanel(
            parent, "CONVERSION QUEUE  (top plays first when combining)",
            AAX_EXTS | AAXC_EXTS,
            on_select=self._on_select, on_change=self._on_aax_queue_change,
            show_order=True,
            empty_hint="Drop .aax files anywhere in the box above.")
        self._status_meter(parent, 2)
        self.aax_queue.grid(row=3, column=0, sticky="nsew")
        self.aax_queue.add_list_button("Sort ↓", self.aax_queue.sort_natural)
        self.aax_queue.add_list_button("Clear", self.aax_queue.clear)

        # ---- its controls, in the sidebar ----
        self.aax_title_var = ctk.StringVar(value="")
        self.aax_author_var = ctk.StringVar(value="")
        self.aax_title_placeholder = "auto — from the parts' tags or names"

        self.aax_options = ctk.CTkFrame(self.cover_panel.options_slot,
                                        fg_color="transparent")
        self.aax_options.grid_columnconfigure(0, weight=1)
        self.aax_art_var = ctk.BooleanVar(value=True)
        self._sidebar_checkbox(self.aax_options, "Extract & inject cover art",
                               self.aax_art_var, 0)

        self.aax_actions = ctk.CTkFrame(self.cover_panel.actions_slot,
                                        fg_color="transparent")
        self.aax_actions.grid_columnconfigure(0, weight=1)
        self.aax_button = self._sidebar_action(
            self.aax_actions, "Convert to M4B", self.start_aax_conversion, 0)
        self.aax_combine_button = self._sidebar_action(
            self.aax_actions, "Convert & Combine", self.start_aax_combine, 1,
            primary=False)
        self.aax_combine_button.configure(state="disabled", text_color=C_MUTED)

        drop_handler = self._make_drop_handler(
            self.aax_queue, self.aax_drop, AAX_TAB_NAME)
        self.aax_drop.enable_drop(drop_handler)
        self.aax_queue.enable_drop(drop_handler)

    # -- Merge Audiobooks -------------------------------------------------
    def _build_merge_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(2, weight=1)

        self.merge_drop = DropZone(
            parent,
            "Drop multi-part audiobooks here (Part 1, Part 2, …)",
            ".m4b joined losslessly with MP4Box   ·   .mp3 joined with the "
            "FFmpeg concat demuxer",
            on_files=lambda paths: self._add_to(self.merge_queue, paths,
                                                MERGE_TAB_NAME),
            on_browse=lambda: self._browse_files(
                self.merge_queue, "Audiobook parts", sorted(M4B_EXTS | MP3_EXTS)),
            on_browse_folder=lambda: self._browse_folder(self.merge_queue))
        self.merge_drop.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.merge_queue = QueuePanel(
            parent, "MERGE ORDER  (top plays first)", M4B_EXTS | MP3_EXTS,
            on_select=self._on_select, on_change=self._on_merge_queue_change,
            show_order=True,
            empty_hint="Drop the parts above — use ▲ ▼ to set the play order.")
        self._status_meter(parent, 1)
        self.merge_queue.grid(row=2, column=0, sticky="nsew")
        self.merge_queue.add_list_button("Sort ↓", self.merge_queue.sort_natural)
        self.merge_queue.add_list_button("Clear", self.merge_queue.clear)

        # ---- its controls, in the sidebar ----
        self.merge_title_var = ctk.StringVar(value="")
        self.merge_author_var = ctk.StringVar(value="")
        self.merge_title_placeholder = "auto — from the parts' album tag"

        self.merge_options = ctk.CTkFrame(self.cover_panel.options_slot,
                                          fg_color="transparent")
        self.merge_options.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(self.merge_options,
                     text="Joins parts you have already converted, or updates "
                          "tags & cover on one .m4b losslessly.",
                     anchor="w", justify="left", wraplength=270,
                     font=ctk.CTkFont(size=11), text_color=C_MUTED).grid(
                         row=0, column=0, sticky="w", pady=(0, 4))

        self.merge_actions = ctk.CTkFrame(self.cover_panel.actions_slot,
                                          fg_color="transparent")
        self.merge_actions.grid_columnconfigure(0, weight=1)
        self.merge_button = self._sidebar_action(
            self.merge_actions, "Merge Audiobooks", self.start_merge, 0)
        self.merge_retag_button = self._sidebar_action(
            self.merge_actions, "Save Tags & Cover", self.start_m4b_retag, 1,
            primary=False)
        self.merge_retag_button.configure(state="disabled", text_color=C_MUTED)

        drop_handler = self._make_drop_handler(
            self.merge_queue, self.merge_drop, MERGE_TAB_NAME)
        self.merge_drop.enable_drop(drop_handler)
        self.merge_queue.enable_drop(drop_handler)

    # -- swap the sidebar controls when the tab changes -------------------
    #: per tab: title, author, placeholder, options and actions
    def _tab_controls(self) -> dict:
        return {
            AAX_TAB_NAME: (self.aax_title_var, self.aax_author_var,
                           self.aax_title_placeholder,
                           self.aax_options, self.aax_actions),
            MP3_TAB_NAME: (self.mp3_title_var, self.mp3_author_var,
                           self.mp3_title_placeholder,
                           self.mp3_options, self.mp3_actions),
            MERGE_TAB_NAME: (self.merge_title_var, self.merge_author_var,
                             self.merge_title_placeholder,
                             self.merge_options, self.merge_actions),
        }

    def _show_tab_controls(self, name: str) -> None:
        self.cover_panel.lock_fields()
        for tab, entry in self._tab_controls().items():
            title_var, author_var, placeholder, options, actions = entry
            for widget in (options, actions):
                if tab == name:
                    widget.grid(row=0, column=0, sticky="ew")
                else:
                    widget.grid_remove()
            if tab == name:
                self.cover_panel.bind_book(title_var, placeholder, author_var)
        if name == MP3_TAB_NAME:
            self._editor_arm_cover()
        self._refresh_action_buttons()

    # ------------------------------------------------- title and author
    def _book_field_edit(self, field, editing: bool) -> None:
        """Only one of the two is open at a time."""
        if not editing:
            return
        panel = self.cover_panel
        other = (panel.author_field if field is panel.title_field
                 else panel.title_field)
        if other.editing:
            other.revert()

    def _save_book_field(self, field) -> None:
        panel = self.cover_panel
        which = "title" if field is panel.title_field else "author"
        if field.commit():
            self._mark_book_edited(which)

    def _mark_book_edited(self, which: str) -> None:
        """Stop auto-filling a value the user has set themselves."""
        tab = self.tabs.get()
        if tab == MP3_TAB_NAME:
            setattr(self, f"_mp3_{which}_is_auto", False)
            setattr(self, f"_editor_{which}_is_auto", False)
            return
        prefix = {AAX_TAB_NAME: "_aax", MERGE_TAB_NAME: "_merge"}.get(tab)
        if prefix is None:          # a tab with no auto-filled book fields
            return
        setattr(self, f"{prefix}_{which}_is_auto", False)

    def _quieten_resize_events(self) -> None:
        """Stop the window's own resize handler firing for every widget.

        A binding on a toplevel is on that toplevel's bind tag, and Tk puts
        that tag on every widget inside it -- so CustomTkinter's window
        <Configure> handler, which only wants to know the window's own size,
        was called once for every child widget that moved. Opening one
        chapter in a forty-row list meant twelve thousand of those calls and
        twenty-four thousand round trips into Tcl.

        The test is made in Tcl, before Python is entered at all, because the
        cost being avoided is the dispatch itself.
        """
        try:
            handler = self.register(
                lambda: ctk.CTk._update_dimensions_event(self, None))
            self.tk.call("bind", self._w, "<Configure>",
                         'if {"%W" eq "' + str(self._w) + '"} { '
                         + handler + ' }')
        except Exception:
            pass                     # a slower window is better than no window

    def _status_meter(self, parent, row: int) -> StatusMeter:
        """Put a status meter in one tab, just above that tab's list."""
        meter = StatusMeter(parent, on_cancel=self.request_cancel)
        meter.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        self.meters.append(meter)
        return meter

    # The four meters are identical and only one is visible, so reading any
    # of them answers "what does the window say"; writing goes to all.
    @property
    def status_label(self):
        return self.meters[0].status_label

    @property
    def percent_label(self):
        return self.meters[0].percent_label

    @property
    def progress(self):
        return self.meters[0].progress

    @property
    def cancel_button(self):
        return self.meters[0].cancel_button

    def destroy(self) -> None:
        """Shut down cleanly: no pending timers, no audio left playing.

        afplay is a child process, so without this a preview carries on after
        the window has gone -- and every queued after() callback fires into a
        destroyed widget tree.
        """
        self._editor_stop_ticking()
        for name in ("_editor_refresh_job", "_tool_prompt_job"):
            pending = getattr(self, name, None)
            if pending is not None:
                try:
                    self.after_cancel(pending)
                except Exception:
                    pass
                setattr(self, name, None)
        # Only the callbacks we scheduled ourselves. Cancelling the ids that
        # Tcl reports would delete commands Tkinter's own teardown still
        # expects to delete, and destroy() then fails outright.
        for timer in list(getattr(self, "_timers", [])):
            try:
                self.after_cancel(timer)
            except Exception:
                pass
        self._timers = []
        player = getattr(self, "editor_player", None)
        if player is not None:
            try:
                player.dispose()
            except Exception:
                pass
        super().destroy()

    # ------------------------------------------------ thread-safe UI bridge
    def post(self, func: Callable) -> None:
        """Queue a callable to run on the Tk main thread."""
        self.ui_queue.put(func)

    def _drain_ui_queue(self) -> None:
        # Cap each slice so a burst of background callbacks yields back to Tk's
        # event loop and never starves scrolling, clicks, or typing.
        deadline = time.monotonic() + 0.035
        more = False
        for count in range(80):
            try:
                func = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                func()
            except Exception:
                traceback.print_exc()
            if count >= 0 and time.monotonic() > deadline and not self.ui_queue.empty():
                more = True
                break
        if not self._closing:
            delay = 10 if more else 50
            self._timers.append(self.after(delay, self._drain_ui_queue))
            del self._timers[:-4]

    def log(self, message: str, level: str = "info") -> None:
        self.log_panel.append(message, level)

    def _log_from_worker(self, message: str, level: str = "info") -> None:
        self.post(lambda: self.log(message, level))

    def set_status(self, text: str) -> None:
        for meter in self.meters:
            meter.status_label.configure(text=text)

    def set_progress(self, fraction: float, label: Optional[str] = None) -> None:
        shown = label if label is not None else f"{fraction * 100:5.1f}%"
        for meter in self.meters:
            meter.progress.set(max(0.0, min(1.0, fraction)))
            meter.percent_label.configure(text=shown)

    def _set_indeterminate(self, active: bool) -> None:
        for meter in self.meters:
            try:
                if active:
                    meter.progress.configure(mode="indeterminate")
                    meter.progress.start()
                else:
                    meter.progress.stop()
                    meter.progress.configure(mode="determinate")
            except Exception:
                pass

    def _arm_cancel(self, armed: bool) -> None:
        """Offer Cancel on every tab, or on none."""
        for meter in self.meters:
            meter.cancel_button.configure(
                state="normal" if armed else "disabled",
                text_color=C_TEXT if armed else C_MUTED)

    def _scale_progress(self, index: int, total: int) -> None:
        total = max(1, total)
        self._prog_base = index / total
        self._prog_span = 1.0 / total

    def _progress_from_worker(self, fraction: float) -> None:
        base = getattr(self, "_prog_base", 0.0)
        span = getattr(self, "_prog_span", 1.0)
        overall = base + fraction * span
        now = time.time()
        if now - self._last_progress_push < 0.12:
            return
        self._last_progress_push = now
        item = getattr(self, "_current_item", None)
        panel = getattr(self, "_current_panel", None)
        percent = int(fraction * 100)

        def apply():
            self.set_progress(overall)
            if item is not None and panel is not None:
                panel.update_item(item, detail=f"{item.status.lower()}…  {percent}%")
        self.post(apply)

    # ------------------------------------------------------------ selection
    def _on_select(self, item: Optional[QueueItem]) -> None:
        if item is None:
            self.cover_panel.show_placeholder()
            self._refresh_action_buttons()
            return
        self.cover_panel.show_item(item)
        self._refresh_action_buttons()
        self.cover_panel.set_cover_actions(
            True, item.custom_cover is not None and self._item_had_cover(item))
        key = str(item.path)
        self.cover_panel.expect_cover(key)
        if item.custom_cover and item.custom_cover.exists():
            self.cover_panel.show_cover(key, item.custom_cover)
        else:
            cached = cover_cache_path(item.path)
            if cached.exists():
                self.cover_panel.show_cover(key, cached)
            else:
                self.meta_pool.submit(self._extract_preview_cover, item, key, cached)
        if item.info is None:
            self.meta_pool.submit(self._probe_item, item, self._activation_raw())

    def _extract_preview_cover(self, item: QueueItem, key: str, cached: Path) -> None:
        try:
            result = extract_cover(item.path, cached)
        except Exception:
            result = None
        self.post(lambda: self.cover_panel.show_cover(key, result))

    def _probe_item(self, item: QueueItem, activation: str = "") -> None:
        """Runs in the probe pool. Never touch Tk state from here."""
        try:
            item.info = probe_media(item.path, activation)
        except Exception as exc:
            self._log_from_worker(f"Could not read {item.name}: {exc}", "warn")
            return
        if item.info.error:
            self._log_from_worker(f"ffprobe on {item.name}: {item.info.error}", "warn")

        def apply():
            for panel in (self.aax_queue, self.merge_queue):
                if item in panel.items:
                    panel.update_item(item)
                    if panel.selected is item:
                        self.cover_panel.show_item(item)
            # metadata usually beats the filename as a source for the title
            if item in self.aax_queue.items:
                self._on_aax_queue_change()
            if item in self.merge_queue.items:
                self._on_merge_queue_change()
        self.post(apply)

    # ------------------------------------------------------------- adding
    def _add_to(self, panel: QueuePanel, paths: list, tab_name: str) -> None:
        """Queue what was dropped or chosen.

        Walking a folder can take a long time -- someone dropping a whole drive
        or their home folder would otherwise freeze the window -- so anything
        involving a directory is scanned on a worker thread.
        """
        paths = [Path(p) for p in paths]
        has_folder = False
        for path in paths:
            try:
                if path.is_dir():
                    has_folder = True
                    break
            except OSError:
                pass
        if not has_folder:
            skipped: list = []
            files = collect_audio_files(paths, panel.allowed, skipped)
            self._add_collected(panel, files, tab_name, skipped)
            return

        allowed = set(panel.allowed)
        self.set_status("Looking through the folder…")

        def scan():
            skipped: list = []
            try:
                files = collect_audio_files(paths, allowed, skipped)
            except Exception as exc:
                self._log_from_worker(f"Could not read the folder: {exc}", "err")
                files = []
            self.post(lambda: self._add_collected(panel, files, tab_name, skipped))

        threading.Thread(target=scan, daemon=True, name="folder-scan").start()

    def _add_collected(self, panel: QueuePanel, files: list, tab_name: str,
                       skipped: Optional[list] = None) -> None:
        added, rejected = panel.add_files(files)
        if not self.busy:
            self.set_status("Ready")
        for path in (skipped or []):
            self.log(f"Ignored {Path(path).name} — it is inside an unfinished "
                     f"download and is only part of a file.", "warn")
        if added:
            self.log(f"Added {len(added)} file(s) to {tab_name}.", "ok")
            activation = self._activation_raw()
            for item in added:
                self.meta_pool.submit(self._probe_item, item, activation)
        if rejected:
            self.log(f"{rejected} file(s) were already queued.", "warn")
        if not added and not rejected:
            wanted = ", ".join(sorted(panel.allowed))
            self.log(f"Nothing added — {tab_name} accepts: {wanted}", "warn")

    def _make_drop_handler(self, panel: QueuePanel, zone: DropZone, tab_name: str):
        def handler(event):
            zone.highlight(False)
            paths = parse_drop_data(self, event.data)
            self._add_to(panel, paths, tab_name)
            return event.action
        return handler

    def _browse_files(self, panel: QueuePanel, label: str, extensions: list) -> None:
        patterns = " ".join(f"*{ext}" for ext in extensions)
        chosen = filedialog.askopenfilenames(
            title=f"Select {label}", initialdir=str(Path.home() / "Desktop"),
            filetypes=[(label, patterns), ("All files", "*.*")])
        if chosen:
            self._add_to(panel, [Path(p) for p in chosen], label)

    def _browse_folder(self, panel: QueuePanel) -> None:
        chosen = filedialog.askdirectory(title="Select a folder of audiobooks",
                                         initialdir=str(Path.home() / "Desktop"))
        if chosen:
            self._add_to(panel, [Path(chosen)], "folder")

    def _active_tab_browse_files(self) -> None:
        current = self.tabs.get()
        if current == MP3_TAB_NAME:
            self._editor_browse()
        elif current == MERGE_TAB_NAME:
            self._browse_files(self.merge_queue, "Audiobook parts",
                               sorted(M4B_EXTS | MP3_EXTS))
        else:
            self._browse_files(self.aax_queue, "AAX audiobooks",
                               sorted(AAX_EXTS | AAXC_EXTS))

    def _load_launch_arguments(self, argv: list) -> None:
        """Accept files passed by Finder ("Open With…" / drag onto the app icon)."""
        paths = [Path(a) for a in argv if not str(a).startswith("-")]
        paths = [p for p in paths if p.exists()]
        if not paths:
            return
        aax = collect_audio_files(paths, AAX_EXTS | AAXC_EXTS)
        sources = collect_audio_files(paths, MP3_IN_EXTS)
        books = collect_audio_files(paths, M4B_EXTS)
        if aax:
            self._add_to(self.aax_queue, aax, AAX_TAB_NAME)
        if sources:
            self._editor_add(sources)
        if books:
            self._add_to(self.merge_queue, books, MERGE_TAB_NAME)
        # show whichever tab actually received something
        for received, tab in ((aax, AAX_TAB_NAME), (sources, MP3_TAB_NAME),
                              (books, MERGE_TAB_NAME)):
            if received:
                self.tabs.set(tab)
                break

    def _suggest_author(self, panel: QueuePanel, variable, flag: str) -> None:
        """Fill the author in from the queue, until the user overrides it."""
        if not getattr(self, flag, True):
            return
        for item in panel.items:
            if item.info and item.info.author:
                variable.set(item.info.author)
                return
        variable.set("")

    #: every button that starts a job, and so can become the way to stop it
    ACTION_BUTTONS = ("aax_button", "aax_combine_button", "mp3_button",
                      "merge_button", "merge_retag_button",
                      "editor_primary", "editor_apply_m4b_button",
                      "editor_split_button")

    STOP_LABEL = "■  Stop"

    def _remember_resting(self, button) -> None:
        """Keep how a button looks, and what it does, when it is at rest."""
        button._resting = {key: button.cget(key) for key in
                           ("text", "fg_color", "hover_color", "text_color",
                            "command")}

    def _show_as_stop(self, button) -> None:
        """Turn the button that started a job into the way to stop it.

        Cancel also sits in the status bar, but that is not where anyone
        looks: they look at the button they just pressed, which until now
        went grey and did nothing.
        """
        if not getattr(button, "_stopping", False):
            self._remember_resting(button)
            button._stopping = True
        button.configure(text=self.STOP_LABEL, state="normal", fg_color=C_ERR,
                         hover_color=C_ERR_HOVER, text_color="#ffffff",
                         command=self.request_cancel)

    def _show_as_itself(self, button) -> None:
        """Put a button that was a Stop back the way it was."""
        if getattr(button, "_stopping", False):
            button._stopping = False
            resting = getattr(button, "_resting", None)
            if resting:
                button.configure(**resting)

    def _refresh_action_buttons(self, enabled: Optional[bool] = None) -> None:
        """Enable the primary actions. Combining needs at least two parts.

        The one that started the job in hand becomes a Stop instead of going
        grey, so it can be called off from where it was set going.
        """
        if enabled is None:
            enabled = not self.busy
        state = "normal" if enabled else "disabled"
        stopper = None if enabled else getattr(self, "_job_button", None)
        for name in self.ACTION_BUTTONS:
            button = getattr(self, name, None)
            if button is None:
                continue
            if name == stopper:
                self._show_as_stop(button)
                continue
            self._show_as_itself(button)
            if name == "editor_primary":
                # its label follows the work, so the remembered one is stale
                button.configure(text=self._editor_primary_label())
            if name not in ("aax_combine_button", "merge_retag_button",
                            "editor_apply_m4b_button", "editor_split_button"):
                button.configure(state=state)
        combine = getattr(self, "aax_combine_button", None)
        if combine is not None and stopper != "aax_combine_button":
            can_combine = enabled and len(self.aax_queue.items) >= 2
            combine.configure(state="normal" if can_combine else "disabled",
                              text_color=C_TEXT if can_combine else C_MUTED)
        retag = getattr(self, "merge_retag_button", None)
        if retag is not None and stopper != "merge_retag_button":
            can_retag = enabled and self._merge_retag_target() is not None
            retag.configure(state="normal" if can_retag else "disabled",
                            text_color=C_TEXT if can_retag else C_MUTED)
        self._editor_refresh_m4b_action(enabled)

    def _on_aax_queue_change(self) -> None:
        self._suggest_author(self.aax_queue, self.aax_author_var,
                             "_aax_author_is_auto")
        if self._aax_title_is_auto and hasattr(self, "aax_title_var"):
            self.aax_title_var.set(suggest_merge_title(self.aax_queue.items))
        self._refresh_action_buttons()

    # ---------------------------------------------------------- artwork
    def _selected_item(self) -> Optional[QueueItem]:
        """Whichever queue row is highlighted on the tab now showing."""
        panel = {AAX_TAB_NAME: self.aax_queue,
                 MERGE_TAB_NAME: self.merge_queue}.get(self.tabs.get())
        return panel.selected if panel else None

    def _editor_embedded_cover(self) -> Optional[Path]:
        """Cached cover extracted from the first loaded clip that carries artwork."""
        for clip in self.editor_timeline.clips:
            if clip.has_cover:
                cached = cover_cache_path(clip.path)
                if cached.exists() and cached.stat().st_size > 0:
                    return cached
        return None

    def _editor_set_cover(self, chosen: Path) -> None:
        """Use an image as the cover for the book being built."""
        clips = self.editor_timeline.clips
        key = clips[0].path if clips else (APP_DIR / "editor-cover")
        try:
            stored = store_custom_cover(Path(chosen), key)
        except Exception as exc:
            messagebox.showerror(
                APP_NAME, f"That image could not be used:\n\n{chosen}\n\n"
                          f"{type(exc).__name__}: {exc}")
            return
        self.editor_cover = stored
        self.cover_panel.expect_cover("editor")
        self.cover_panel.show_cover("editor", stored)
        self._editor_cover_shown = stored
        self.cover_panel.set_cover_actions(True, self._editor_embedded_cover() is not None)
        self.log(f"Cover art set from {Path(chosen).name}.", "ok")
        self._editor_refresh()

    def _editor_arm_cover(self) -> None:
        """Show custom or embedded cover on the unified MP3 -> M4B tab."""
        embedded = self._editor_embedded_cover()
        shown = self.editor_cover if (self.editor_cover and Path(self.editor_cover).exists()) else embedded
        already_shown = (
            self.cover_panel._current_key == "editor"
            and getattr(self, "_editor_cover_shown", None) == shown
        )
        if not already_shown:
            self.cover_panel.expect_cover("editor")
            self.cover_panel.show_cover("editor", shown)
            self._editor_cover_shown = shown
        self.cover_panel.set_cover_actions(
            True, self.editor_cover is not None and embedded is not None)

    def _item_had_cover(self, item: QueueItem) -> bool:
        """True when the file carries artwork of its own."""
        if item.info is not None and getattr(item.info, "has_cover", False):
            return True
        cached = cover_cache_path(item.path)
        return cached.exists() and cached.stat().st_size > 0

    def _drop_cover(self, event) -> str:
        """An image dropped onto the artwork becomes the artwork."""
        paths = parse_drop_data(self, event.data)
        images = [p for p in paths
                  if Path(p).suffix.lower() in IMAGE_EXTS]
        if not images:
            self.log("That was not an image, so the cover art is unchanged.",
                     "warn")
            return event.action
        if self.tabs.get() == EDITOR_TAB_NAME:
            self._editor_set_cover(Path(images[0]))
            return event.action
        item = self._selected_item()
        if item is None:
            self.log("Select a file in the queue before dropping a cover.",
                     "warn")
            return event.action
        self._apply_cover(item, Path(images[0]))
        return event.action

    def change_cover(self) -> None:
        """Replace the artwork that will be written into the conversion."""
        editing = self.tabs.get() == EDITOR_TAB_NAME
        item = self._selected_item()
        if item is None and not editing:
            messagebox.showinfo(APP_NAME, "Select a file in the queue first.")
            return
        chosen = filedialog.askopenfilename(
            title="Choose the cover image",
            initialdir=str(Path.home() / "Pictures"),
            filetypes=[("Images", " ".join(f"*{e}" for e in IMAGE_EXTS)),
                       ("All files", "*.*")])
        if not chosen:
            return
        if editing:
            self._editor_set_cover(Path(chosen))
            return
        self._apply_cover(item, Path(chosen))

    def _apply_cover(self, item: QueueItem, chosen: Path) -> None:
        """Use `chosen` as the artwork for `item`, however it was picked."""
        try:
            stored = store_custom_cover(Path(chosen), item.path)
        except Exception as exc:
            messagebox.showerror(
                APP_NAME, f"That image could not be used:\n\n{chosen}\n\n"
                          f"{type(exc).__name__}: {exc}")
            self.log(f"Cover art unchanged — {Path(chosen).name} could not be read.",
                     "err")
            return

        # keep the file's own artwork so Revert has something to go back to
        original = cover_cache_path(item.path)
        if not original.exists():
            extract_cover(item.path, original)

        item.custom_cover = stored
        self.cover_panel.expect_cover(str(item.path))
        self.cover_panel.show_cover(str(item.path), stored)
        # Revert means "put back what the file had". A file with no artwork of
        # its own has nothing to put back, so offering it would be a lie.
        self.cover_panel.set_cover_actions(True, self._item_had_cover(item))
        self.log(f"Cover art for {item.name} replaced with {Path(chosen).name} — "
                 f"it will be written into the converted file.", "ok")

    def revert_cover(self) -> None:
        """Put the file's own artwork back."""
        if self.tabs.get() == MP3_TAB_NAME:
            if self.editor_cover is None:
                return
            self._cleanup(self.editor_cover)
            self.editor_cover = None
            self._editor_arm_cover()
            self.log("Cover art reverted to the original.", "info")
            return
        item = self._selected_item()
        if item is None or item.custom_cover is None:
            return
        self._cleanup(item.custom_cover)
        item.custom_cover = None
        self.cover_panel.set_cover_actions(True, False)
        key = str(item.path)
        self.cover_panel.expect_cover(key)
        original = cover_cache_path(item.path)
        if original.exists():
            self.cover_panel.show_cover(key, original)
        else:
            self.meta_pool.submit(self._extract_preview_cover, item, key, original)
        self.log(f"Cover art for {item.name} reverted to the original.", "info")

    def _cover_for(self, item: QueueItem, work_name: str) -> Optional[Path]:
        """The artwork to embed: the user's choice, else the file's own.

        Runs on a worker thread. Never returns the stored custom cover for
        deletion -- only extracted temporaries are disposable.
        """
        if item.custom_cover:
            if item.custom_cover.exists():
                self._log_from_worker(
                    f"Using the replacement cover art for {item.name}.", "info")
                return item.custom_cover
            # a replacement was chosen but its stored copy has gone; say so
            # rather than quietly writing the original artwork instead
            self._log_from_worker(
                f"The replacement cover for {item.name} is missing from "
                f"{COVER_DIR.name}/ — falling back to the file's own artwork.",
                "err")
        return extract_cover(item.path, TEMP_DIR / work_name, self.runner,
                             self._log_from_worker)

    def _drop_work_cover(self, item: QueueItem, cover: Optional[Path]) -> None:
        """Delete an extracted temporary, but keep a user-chosen cover."""
        if cover and (not item.custom_cover or cover != item.custom_cover):
            self._cleanup(cover)

    def _on_merge_queue_change(self) -> None:
        self._suggest_author(self.merge_queue, self.merge_author_var,
                             "_merge_author_is_auto")
        if self._merge_title_is_auto:
            self.merge_title_var.set(suggest_merge_title(self.merge_queue.items))
        self._refresh_action_buttons()

    def _restore_output_dir(self) -> str:
        """Apply the saved output folder. Returns a note to log, if any.

        A folder that has gone away (an unplugged drive, a deleted folder) falls
        back to the project folder rather than failing later mid-conversion.
        """
        saved = load_settings().get("output_dir")
        if not saved:
            return ""
        candidate = Path(saved).expanduser()
        if candidate == APP_DIR:
            return ""
        problem = folder_problem(candidate)
        if problem:
            return (f"Saved output folder {display_path(candidate)} is unavailable "
                    f"({problem}) — using {display_path(APP_DIR)} for now.")
        set_output_dir(candidate)
        return ""

    def change_output_folder(self) -> None:
        """Pick where finished conversions are saved. Remembered between launches."""
        if self.busy:
            messagebox.showinfo(
                APP_NAME, "A conversion is running.\n\nFinish or cancel it before "
                          "changing the output folder.")
            return
        chosen = filedialog.askdirectory(
            title="Choose where finished conversions are saved",
            initialdir=str(OUTPUT_DIR if OUTPUT_DIR.is_dir() else Path.home()))
        if not chosen:
            return
        target = Path(chosen).expanduser().resolve()
        if target == OUTPUT_DIR:
            self.log(f"Output folder unchanged ({display_path(target)}).", "info")
            return
        problem = folder_problem(target)
        if problem:
            messagebox.showerror(
                APP_NAME, f"That folder cannot be used:\n\n{target}\n\n{problem}")
            self.log(f"Output folder unchanged — {display_path(target)}: {problem}",
                     "err")
            return

        set_output_dir(target)
        self.cover_panel.set_output_path(OUTPUT_DIR)
        self.set_status(f"Saving to {display_path(OUTPUT_DIR)}")
        self.log(f"Conversions will now be saved to {OUTPUT_DIR}", "ok")
        if not save_settings({"output_dir": str(OUTPUT_DIR)}):
            self.log("Could not save the choice — it will reset when the app "
                     "restarts.", "warn")

    def open_output_folder(self) -> None:
        try:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(
                APP_NAME, f"The output folder is not reachable:\n\n{OUTPUT_DIR}\n\n"
                          f"{exc.strerror or exc}\n\nPick another with Change Folder…")
            return
        reveal_in_finder(OUTPUT_DIR)
        where = "Explorer" if IS_WINDOWS else "Finder"
        self.log(f"Revealed {OUTPUT_DIR} in {where}.", "info")

    # -------------------------------------------------------- updates
    def _check_for_updates_async(self) -> None:
        """Quietly check GitHub Releases in the background; skipped in tests."""
        if (self._closing
                or os.environ.get("AAX_TOOLKIT_NO_UPDATE_CHECK")
                or os.environ.get("AAX_TOOLKIT_DIR")):
            return
        def worker():
            info = fetch_latest_release()
            if info and is_newer_version(info.version, APP_VERSION):
                self.post(lambda: self._show_update_available(info))
        threading.Thread(target=worker, daemon=True).start()

    def _show_update_available(self, info: ReleaseInfo) -> None:
        """Surface the compact header update pill when a newer version exists."""
        if self._closing:
            return
        self._available_update = info
        self.update_button.configure(text=f"↑ Update v{info.version}")
        self.update_button.grid()
        self.log(f"Update available: {APP_NAME} v{info.version} "
                 f"(you have v{APP_VERSION}). Click the Update button to install.",
                 "info")

    def _on_update_clicked(self) -> None:
        info = self._available_update
        if info is None:
            return
        if self.busy:
            messagebox.showinfo(
                APP_NAME,
                "A conversion is currently running.\n\nWait for it to finish "
                "before installing the update.")
            return
        if not info.download_url:
            webbrowser.open(info.page_url)
            return
        size_note = f" ({info.size / 1e6:.0f} MB)" if info.size > 0 else ""
        if not messagebox.askyesno(
                APP_NAME,
                f"{APP_NAME} v{info.version} is available (you have v{APP_VERSION}).\n\n"
                f"Download and install the update now{size_note}?\n\n"
                "Your activation bytes, theme, save folder, and listening model "
                "will all be kept."):
            return
        if not self._begin_job(f"Downloading {APP_NAME} v{info.version}…"):
            return
        if info.size <= 0:
            self._set_indeterminate(True)
        self._run_job(self._job_install_update, info)

    def _job_install_update(self, info: ReleaseInfo) -> None:
        dest = TEMP_DIR / "updates" / (info.asset_name or f"update-{info.version}")
        self._log_from_worker(
            f"Downloading {APP_NAME} v{info.version} from {info.download_url}", "info")
        try:
            downloaded = download_update_file(
                info.download_url,
                dest,
                expected_size=info.size,
                on_progress=lambda f: self.post(
                    lambda v=f: self.set_progress(v, f"{v * 100:5.1f}%")),
                should_cancel=lambda: self.runner.cancel_event.is_set(),
            )
        except Cancelled:
            self.post(lambda: self._end_job("Update download cancelled.", "warn"))
            return
        except Exception as exc:
            self._log_from_worker(f"Update download failed: {exc}", "err")
            self.post(lambda: (
                self._end_job("Update download failed.", "err"),
                messagebox.showerror(
                    APP_NAME,
                    f"Could not download the update:\n\n{exc}\n\n"
                    f"You can also download it manually from:\n{info.page_url}")))
            return

        def finish_and_apply():
            self._end_job(f"Downloaded {APP_NAME} v{info.version} — installing…", "ok")
            try:
                if IS_WINDOWS:
                    launch_windows_update(downloaded)
                    self.on_close()
                elif IS_MACOS:
                    auto, mode = stage_macos_update(downloaded)
                    if auto:
                        self.on_close()
                    else:
                        messagebox.showinfo(
                            APP_NAME,
                            f"Downloaded {APP_NAME} v{info.version} and opened the "
                            "disk image.\n\nDrag the new app into your Applications "
                            "folder to finish updating.")
                else:
                    webbrowser.open(info.page_url)
            except Exception as exc:
                self.log(f"Could not launch update installer: {exc}", "err")
                messagebox.showerror(
                    APP_NAME,
                    f"Downloaded the update, but could not start the installer:\n\n{exc}")

        self.post(finish_and_apply)

    # -------------------------------------------------------- job plumbing
    def _startup_report(self) -> None:
        self.log(f"{APP_NAME} ready.", "head")
        self.log(f"Output folder: {OUTPUT_DIR}", "info")
        if self._output_notice:
            self.log(self._output_notice, "warn")
        self.log(f"Drag & drop ready (tkdnd {self.TkdndVersion}).", "info")
        if self.scroll_router.available:
            self.log("Trackpad scrolling ready (Tk "
                     f"{self.tk.call('info', 'patchlevel')}).", "info")
        else:
            self.log("This Tk build has no trackpad scroll event — use a mouse "
                     "wheel or the scrollbars.", "warn")
        for name, path in (("ffmpeg", FFMPEG), ("AtomicParsley", ATOMICPARSLEY),
                           ("MP4Box", MP4BOX)):
            if path:
                self.log(f"Found {name}: {path}", "info")
            else:
                self.log(f"MISSING {name} — install it with Homebrew.", "err")
        if not FFPROBE:
            self.log("MISSING ffprobe — durations and chapter counts are unavailable.", "warn")
        missing = [n for n, p in (("ffmpeg", FFMPEG), ("AtomicParsley", ATOMICPARSLEY),
                                  ("MP4Box", MP4BOX)) if not p]
        if missing:
            command = self._install_command(missing)
            self.log(command, "warn")
            self._tool_prompt_job = self.after(
                400, lambda: self._prompt_for_missing_tools(missing))

    @staticmethod
    def _install_command(missing: list) -> str:
        formulae = []
        for name in missing:
            formula = BREW_FORMULAE.get(name)
            if formula and formula not in formulae:
                formulae.append(formula)
        return "brew install " + " ".join(formulae)

    def _prompt_for_missing_tools(self, missing: list) -> None:
        """Tell the user plainly what to install. A log line is easy to miss."""
        names = ", ".join(missing)
        plural = "them" if len(missing) > 1 else "it"
        if IS_WINDOWS:
            messagebox.showerror(
                APP_NAME,
                f"{APP_NAME} converts audiobooks using {names}, and could not "
                f"find {plural} in the app's tools folder.\n\n"
                "Reinstalling Audiobook Toolkit will restore the missing tools.")
            return
        command = self._install_command(missing)
        has_brew = bool(find_tool("brew"))
        if has_brew:
            how = f"Paste this into Terminal:\n\n    {command}"
        else:
            how = ("Homebrew is not installed either. Install it first from "
                   "https://brew.sh, then run:\n\n"
                   f"    {command}")
        if messagebox.askyesno(
                APP_NAME,
                f"{APP_NAME} converts audiobooks using {names}, and could not "
                f"find {plural} on this Mac.\n\n{how}\n\n"
                "Copy that command to the clipboard now?"):
            try:
                self.clipboard_clear()
                self.clipboard_append(command)
                self.log("Install command copied to the clipboard.", "ok")
            except Exception:
                self.log(f"Could not reach the clipboard — the command is: "
                         f"{command}", "warn")

    def request_cancel(self) -> None:
        if self.busy:
            self.log("Cancelling — stopping the current process…", "warn")
            self.set_status("Cancelling…")
            self.runner.request_cancel()

    def _begin_job(self, status: str, button: Optional[str] = None) -> bool:
        if self.busy:
            messagebox.showinfo(APP_NAME, "A conversion is already running.\n\n"
                                          "Wait for it to finish, or press Cancel.")
            return False
        self.busy = True
        self._job_button = button
        self.sleep_guard.acquire()
        self.runner.reset()
        self._overwrite = bool(self.overwrite_var.get())
        self._partial_output = None
        self._current_items = []
        self._prog_base, self._prog_span = 0.0, 1.0
        self.set_status(status)
        self.set_progress(0.0, "  0.0%")
        self._arm_cancel(True)
        self._refresh_action_buttons(enabled=False)
        return True

    def _end_job(self, status: str, level: str = "ok") -> None:
        self.busy = False
        self._job_button = None
        self.sleep_guard.release()
        self._current_item = None
        self._current_panel = None
        self._current_items = []
        self._set_indeterminate(False)
        self.set_status(status)
        self._arm_cancel(False)
        self._refresh_action_buttons(enabled=True)
        self.log(status, level)
        # Skip notifications on user cancellation or withdrawn headless windows.
        if level in ("ok", "err") and "cancelled" not in status.lower():
            try:
                visible = bool(self.winfo_viewable())
            except Exception:
                visible = False
            if visible:
                send_notification(APP_NAME, status, level)

    def _run_job(self, worker: Callable, *args) -> None:
        def wrapper():
            try:
                worker(*args)
            except Cancelled:
                item = getattr(self, "_current_item", None)
                panel = getattr(self, "_current_panel", None)
                if item is not None and panel is not None:
                    self._ui(panel, item, "Cancelled", "stopped before finishing")
                elif panel is not None:
                    # a combine works on the whole queue at once, so there is no
                    # single "current" row to mark
                    for queued in getattr(self, "_current_items", []):
                        if queued.status not in ("Done", "Failed", "Skipped"):
                            self._ui(panel, queued, "Cancelled",
                                     "stopped before finishing")
                partial = getattr(self, "_partial_output", None)
                if partial is not None and Path(partial).exists():
                    self._cleanup(partial)
                    self._log_from_worker(
                        f"Discarded the incomplete {Path(partial).name}.", "warn")
                root = staging_root()
                if root.exists():
                    staged = len(list(root.glob("*.m4b")))
                    shutil.rmtree(root, ignore_errors=True)
                    if staged:
                        self._log_from_worker(
                            f"Discarded {staged} part(s) that had been converted "
                            f"towards the combined book.", "warn")
                self.post(lambda: self._end_job("Cancelled by user.", "warn"))
            except Exception as exc:
                detail = traceback.format_exc(limit=6)
                self._log_from_worker(detail, "err")
                # Python clears `exc` when the except block ends, so a lambda
                # that closes over it raises NameError on the UI thread and the
                # real failure is never shown. Bind the text here instead.
                message = f"Unexpected error: {exc}"
                self.post(lambda: self._end_job(message, "err"))
        threading.Thread(target=wrapper, daemon=True,
                         name="converter").start()

    def _ui(self, panel: QueuePanel, item: QueueItem, status: Optional[str] = None,
            detail: Optional[str] = None) -> None:
        self.post(lambda: panel.update_item(item, status, detail))

    # --------------------------------------------------------- validation
    # ------------------------------------------------- activation bytes
    @staticmethod
    def _activation_problem(value: str) -> str:
        """Empty when the value is usable, else why it is not."""
        cleaned = value.strip().lower().replace("0x", "")
        if not re.fullmatch(r"[0-9a-f]{8}", cleaned):
            return (f"Activation bytes must be exactly 8 hexadecimal characters "
                    f"(0-9, a-f).\n\nGot: {value!r}")
        return ""

    def _activation_state_changed(self, field, editing: bool) -> None:
        """Show Save only while the field is open, and swap the hint."""
        if editing:
            self.activation_save_button.grid(row=0, column=2, sticky="w",
                                             padx=(8, 0), pady=11)
            self.activation_hint.configure(
                text="Return saves, Escape discards, ↺ puts it back",
                text_color=C_ACCENT)
        else:
            self.activation_save_button.grid_remove()
            self.activation_hint.configure(
                text="8 hex characters, specific to the Audible account "
                     "the files came from", text_color=C_MUTED)

    def save_activation(self) -> None:
        """Keep the new value if it is usable, and lock the field again."""
        previous = self.activation_field._backup
        problem = self._activation_problem(self.activation_var.get())
        if problem:
            messagebox.showerror(
                APP_NAME, f"{problem}\n\nThe field is still open — correct it, "
                          "or press ↺ to put the old value back.")
            self.activation_entry.focus_set()
            return
        self.activation_var.set(
            self.activation_var.get().strip().lower().replace("0x", ""))
        if not self.activation_field.commit():
            return
        value = self.activation_var.get()
        if value != previous:
            self.log(f"Activation bytes saved: {value}", "ok")
            if not save_settings({"activation_bytes": value}):
                self.log("Could not remember them — they will reset when the "
                         "app restarts.", "warn")

    def _activation_raw(self) -> str:
        """The activation bytes as typed, unvalidated. Main thread only."""
        return self.activation_var.get().strip().lower().replace("0x", "")

    def _activation_bytes(self) -> Optional[str]:
        value = self.activation_var.get().strip().lower().replace("0x", "")
        if not re.fullmatch(r"[0-9a-f]{8}", value):
            messagebox.showerror(
                APP_NAME,
                "Activation bytes must be 8 hexadecimal characters (0-9, a-f).\n\n"
                + (f"Got: {self.activation_var.get()!r}\n\n"
                   if value else "None are set yet.\n\n")
                + "Click the ✎ icon in the ACTIVATION BYTES card at the top of "
                  "the Batch AAX Converter tab to enter your Audible account's "
                  "activation bytes.")
            return None
        return value

    def _resolve_output(self, name: str, suffix: str,
                        reserved: Iterable[Path] = ()) -> Path:
        """Pick the output path. Safe to call from a worker thread.

        `reserved` holds paths already promised to another file in this run --
        the combined book's own name, for instance -- so a part never claims it.
        """
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        reserved = {Path(r) for r in reserved}
        target = OUTPUT_DIR / f"{sanitize_filename(name)}{suffix}"
        if (target.exists() and not self._overwrite) or target in reserved:
            target = unique_path(target, reserved)
        return target

    # ------------------------------------------------------- AAX -> M4B
    def start_aax_conversion(self) -> None:
        items = [i for i in self.aax_queue.items]
        if not items:
            messagebox.showinfo(APP_NAME, "Add some .aax files first.")
            return
        if not FFMPEG:
            messagebox.showerror(APP_NAME, "ffmpeg was not found.\n\nInstall it with:\n"
                                           "brew install ffmpeg")
            return
        needs_activation = any(i.kind == "aax" for i in items)
        activation = self._activation_bytes() if needs_activation else ""
        if needs_activation and activation is None:
            return
        if not self._begin_job(f"Converting {len(items)} audiobook(s) to M4B…",
                               "aax_button"):
            return
        self.aax_queue.reset_statuses()
        key_note = (f"activation bytes {activation}" if activation
                    else "voucher decryption")
        self.log(f"── Batch AAX → M4B  ({len(items)} file(s), "
                 f"{key_note}) ──", "head")
        self._run_job(self._job_aax, items, activation or "", bool(self.aax_art_var.get()))

    def _job_aax(self, items: list, activation: str, inject_art: bool) -> None:
        panel = self.aax_queue
        self._current_panel = panel
        done = failed = skipped = 0

        for index, item in enumerate(items):
            self.runner.check_cancel()
            self._current_item = item
            self._scale_progress(index, len(items))
            self.post(lambda i=item, n=index: self.set_status(
                f"[{n + 1}/{len(items)}] {i.path.name}"))
            status, _output, _info = self._convert_one_aax(
                panel, item, activation, inject_art)
            if status == "done":
                done += 1
            elif status == "failed":
                failed += 1
            else:
                skipped += 1

        self._finish(done, failed, skipped, len(items))

    def _convert_one_aax(self, panel: QueuePanel, item: QueueItem, activation: str,
                         inject_art: bool, reserved: Iterable[Path] = (),
                         dest_dir: Optional[Path] = None) -> tuple:
        """Decrypt one .aax to .m4b, keeping chapters and artwork.

        `dest_dir` sends the result somewhere other than the output folder --
        used to build a combined book out of sight, so only the finished
        audiobook ever appears where the user is looking.

        Updates the item's row as it goes. Returns
        (status, output_path, output_info) where status is
        "done", "failed" or "skipped".
        """
        if item.kind not in ("aax", "aaxc"):
            self._ui(panel, item, "Skipped", "not an .aax or .aaxc file")
            return "skipped", None, None
        if not item.path.exists():
            self._ui(panel, item, "Failed", "file no longer exists")
            return "failed", None, None

        dec_args, dec_problem = decrypt_input_args(item.path, activation)
        if dec_problem:
            label = "Missing voucher" if item.kind == "aaxc" else "Failed"
            self._ui(panel, item, label, dec_problem)
            self._log_from_worker(
                f"Skipping {item.name}: {dec_problem}.", "warn")
            return "skipped", None, None

        if item.info is None:
            item.info = probe_media(item.path, activation)
        total = item.info.duration if item.info else 0.0
        source_chapters = item.info.chapters if item.info else 0

        cover: Optional[Path] = None
        if inject_art:
            self._ui(panel, item, "Cover", "preparing artwork…")
            cover = self._cover_for(
                item, f"work_{sanitize_filename(item.path.stem)[:60]}.jpg")

        if dest_dir is not None:
            dest_dir.mkdir(parents=True, exist_ok=True)
            output = unique_path(
                dest_dir / f"{sanitize_filename(item.path.stem)}.m4b", reserved)
        else:
            output = self._resolve_output(item.path.stem, ".m4b", reserved)
        self._partial_output = output
        self._ui(panel, item, "Converting", "starting…")
        code, output_text = self.runner.run(
            [FFMPEG, "-y", *dec_args, "-i", str(item.path),
             "-c", "copy", "-vn", str(output)], total=total)

        if code != 0:
            reason = self._diagnose_ffmpeg(
                output_text, "" if item.kind == "aaxc" else activation,
                voucher=(item.kind == "aaxc"))
            self._ui(panel, item, "Failed", reason)
            self._log_from_worker(f"✗ {item.name} failed: {reason}", "err")
            for line in output_text.strip().splitlines()[-6:]:
                self._log_from_worker(f"    {line}", "err")
            self._drop_work_cover(item, cover)
            self._partial_output = None
            if output.exists() and output.stat().st_size < 4096:
                output.unlink(missing_ok=True)
            return "failed", None, None

        if cover and ATOMICPARSLEY:
            self._ui(panel, item, "Artwork", "injecting cover…")
            art_code, art_out = self.runner.run(
                [ATOMICPARSLEY, str(output), "--artwork", str(cover), "--overWrite"])
            if art_code != 0:
                self._log_from_worker(
                    f"Artwork injection failed for {output.name} "
                    f"(the audio itself is fine).", "warn")
                for line in art_out.strip().splitlines()[-4:]:
                    self._log_from_worker(f"    {line}", "warn")
        elif cover and not ATOMICPARSLEY:
            self._log_from_worker("AtomicParsley missing — artwork not injected.", "warn")
        self._drop_work_cover(item, cover)

        result = probe_media(output)
        kept = result.chapters
        note = f"{human_size(result.size)}  ·  {kept} chapters"
        if source_chapters and kept < source_chapters:
            note += f" (source had {source_chapters})"
        self._ui(panel, item, "Done", note)
        item.output = output
        self._partial_output = None
        self._log_from_worker(
            f"✓ {output.name}  —  {human_duration(result.duration)}, "
            f"{kept} chapters preserved, {human_size(result.size)}", "ok")
        return "done", output, result

    def _space_problem(self, required: int, staging_root: Path,
                       same_disk_factor: float = 2.0,
                       reason: str = "working space plus the finished file") -> str:
        """Refuse a build that clearly cannot fit, rather than failing halfway."""
        if required <= 0:
            return ""
        try:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            free_output = shutil.disk_usage(OUTPUT_DIR).free
            free_staging = shutil.disk_usage(staging_root).free
            same_disk = (os.stat(staging_root).st_dev == os.stat(OUTPUT_DIR).st_dev)
        except OSError:
            return ""
        if same_disk:
            needed = int(required * same_disk_factor)
            if free_output < needed:
                return (f"Building this book needs about {human_size(needed)} "
                        f"free — {reason} — but only {human_size(free_output)} "
                        f"is available on that disk.")
        else:
            if free_staging < required:
                return (f"About {human_size(required)} of working space is needed on "
                        f"{display_path(staging_root)} while the book is built, but "
                        f"only {human_size(free_staging)} is free there.")
            if free_output < required:
                return (f"The finished book needs about {human_size(required)} in "
                        f"{display_path(OUTPUT_DIR)}, but only "
                        f"{human_size(free_output)} is free there.")
        return ""

    def _combine_space_problem(self, items: list, staging_root: Path) -> str:
        """Refuse an AAX combine that clearly cannot fit, rather than failing halfway."""
        total = 0
        for item in items:
            try:
                total += item.path.stat().st_size
            except OSError:
                pass
        return self._space_problem(
            total, staging_root, same_disk_factor=2.0,
            reason="the converted parts plus the finished file")

    def _m4b_space_problem(self, items: list, bitrate: str,
                           staging_root: Path) -> str:
        """Estimate the finished M4B size (plus AtomicParsley's temp copy)."""
        kbps = int(re.sub(r"\D", "", bitrate or "96") or 96)
        probed = [i.info.duration for i in items if i.info and i.info.duration > 0]
        if len(probed) == len(items) and probed:
            estimated = int(sum(probed) * (kbps * 1000 / 8) * 1.15)
        else:
            estimated = 0
            for item in items:
                try:
                    estimated += item.path.stat().st_size
                except OSError:
                    pass
        # AtomicParsley --overWrite writes a full temp copy while tagging.
        return self._space_problem(
            estimated, staging_root, same_disk_factor=2.0,
            reason="the finished audiobook plus temporary tagging space")

    def _merge_space_problem(self, items: list, mode: str,
                             staging_root: Path) -> str:
        """Refuse a merge that cannot fit (M4B also needs AtomicParsley temp space)."""
        total = 0
        for item in items:
            try:
                total += item.path.stat().st_size
            except OSError:
                pass
        factor = 2.0 if mode == "m4b" else 1.1
        reason = ("the merged audiobook plus temporary tagging space"
                  if mode == "m4b" else "the merged audiobook")
        return self._space_problem(total, staging_root, same_disk_factor=factor,
                                   reason=reason)

    def _warn_about_duplicates(self, items: list) -> None:
        """Flag parts that look like the same file queued twice."""
        by_name: dict = {}
        for item in items:
            by_name.setdefault(item.path.name.lower(), []).append(item)
        for name, group in by_name.items():
            if len(group) > 1:
                self._log_from_worker(
                    f"{len(group)} queued files are both called "
                    f"“{group[0].path.name}” — check they are really different "
                    f"parts before combining.", "warn")

    def _rescue_staged(self, paths: list, staging: Optional[Path]) -> int:
        """Move staged parts into the output folder so a failure loses no work."""
        if staging is None:
            return len(paths)
        moved = 0
        for path in paths:
            try:
                target = unique_path(OUTPUT_DIR / Path(path).name)
                shutil.move(str(path), str(target))
                moved += 1
            except OSError as exc:
                self._log_from_worker(
                    f"Could not keep {Path(path).name}: {exc}", "warn")
        if moved:
            self._log_from_worker(
                f"Moved {moved} converted part(s) into {OUTPUT_DIR.name}/ so the "
                f"work is not lost.", "warn")
        shutil.rmtree(staging, ignore_errors=True)
        return moved

    # ------------------------------------------- AAX -> M4B -> one book
    def start_aax_combine(self) -> None:
        """Convert every queued part, then stitch them into a single .m4b."""
        items = list(self.aax_queue.items)
        if len(items) < 2:
            messagebox.showinfo(
                APP_NAME,
                "Combining needs at least two parts.\n\nDrop the .aax files that "
                "make up the book (Part 1, Part 2, …) and they will be converted "
                "and joined into one audiobook.")
            return
        if not FFMPEG:
            messagebox.showerror(APP_NAME, "ffmpeg was not found.\n\nInstall it with:\n"
                                           "brew install ffmpeg")
            return
        if not MP4BOX:
            messagebox.showerror(APP_NAME, "MP4Box was not found — it is what joins the "
                                           "parts losslessly.\n\nInstall it with:\n"
                                           "brew install gpac")
            return
        needs_activation = any(i.kind == "aax" for i in items)
        activation = self._activation_bytes() if needs_activation else ""
        if needs_activation and activation is None:
            return
        title = self.aax_title_var.get().strip() or suggest_merge_title(items)
        problem = self._combine_space_problem(items, OUTPUT_DIR)
        if problem:
            messagebox.showerror(APP_NAME, f"Not enough disk space.\n\n{problem}")
            self.log(f"Combine refused — {problem}", "err")
            return

        if not self._begin_job(f"Converting and combining {len(items)} parts…",
                               "aax_combine_button"):
            return
        self.aax_queue.reset_statuses()
        key_note = (f"activation bytes {activation}" if activation
                    else "voucher decryption")
        self.log(f"── AAX → M4B → combine  ({len(items)} parts → “{title}.m4b”, "
                 f"{key_note}) ──", "head")
        self.log("The parts are converted out of sight and cleared afterwards, "
                 f"so only the finished book lands in {OUTPUT_DIR.name}/. Use "
                 "Convert to M4B instead if you want the parts as separate "
                 "files.", "info")
        self._run_job(self._job_aax_combine, items, activation or "",
                      bool(self.aax_art_var.get()), title,
                      self.aax_author_var.get())

    def _job_aax_combine(self, items: list, activation: str, inject_art: bool,
                         title: str, author: str = "") -> None:
        panel = self.aax_queue
        self._current_panel = panel
        self._current_items = list(items)
        units = len(items) + 1          # every part, plus the join itself

        # Claim the combined name up front so no part can take it.
        merged = self._resolve_output(title, ".m4b")
        reserved = {merged}

        # Unless the parts are wanted, assemble the book in a scratch folder so
        # the output folder never fills up with files that are about to go away.
        # Parts and the book itself are all assembled out of sight; the plain
        # Convert to M4B action is what produces separate files.
        build = staging = fresh_staging()

        self._log_from_worker(
            "Part order: " + "  →  ".join(i.path.name for i in items), "info")
        self._warn_about_duplicates(items)

        converted: list = []
        converted_items: list = []
        infos: list = []
        done = failed = skipped = 0

        # ---- phase 1: decrypt each part --------------------------------
        for index, item in enumerate(items):
            self.runner.check_cancel()
            self._current_item = item
            self._scale_progress(index, units)
            self.post(lambda i=item, n=index: self.set_status(
                f"[{n + 1}/{len(items)}] converting {i.path.name}"))
            status, output, info = self._convert_one_aax(
                panel, item, activation, inject_art, reserved, dest_dir=staging)
            if status == "done":
                done += 1
                converted.append(output)
                converted_items.append(item)
                infos.append(info)
                reserved.add(output)
            elif status == "failed":
                failed += 1
            else:
                skipped += 1

        if len(converted) < 2:
            rescued = self._rescue_staged(converted, staging)
            kept_note = (f"The {rescued} converted part is in "
                         f"{OUTPUT_DIR.name}/." if rescued else "")
            self.post(lambda: self._end_job(
                f"Only {len(converted)} of {len(items)} parts converted — at least "
                f"two are needed to combine, so nothing was joined. {kept_note}",
                "err" if failed else "warn"))
            return

        # ---- phase 2: join losslessly ----------------------------------
        self._current_item = None
        self._scale_progress(len(items), units)
        self.post(lambda: (self.set_status(
            f"MP4Box: combining {len(converted)} parts…"),
            self._set_indeterminate(True)))
        assembling = build / merged.name
        cmd = [MP4BOX]
        for path in converted:
            cmd += ["-cat", str(path)]
        cmd += ["-new", str(assembling)]
        self._partial_output = assembling
        code, output_text = self.runner.run(cmd)
        self.post(lambda: self._set_indeterminate(False))

        if code != 0:
            for line in output_text.strip().splitlines()[-8:]:
                self._log_from_worker(f"    {line}", "err")
            self._cleanup(assembling)
            self._partial_output = None
            self._rescue_staged(converted, staging)
            shutil.rmtree(build, ignore_errors=True)
            self._log_from_worker(
                "Every converted part was kept, so no work is lost — you can retry "
                "the join from the Merge Audiobooks tab.", "warn")
            self.post(lambda: self._end_job(
                f"Combining failed (exit code {code}) — the {len(converted)} "
                f"converted parts are in {OUTPUT_DIR.name}/.", "err"))
            return

        # ---- artwork and tags on the combined book ---------------------
        # The first converted part is the metadata source: it is already
        # decrypted, so every tag reads cleanly.
        self._tag_m4b(assembling, title, converted[0],
                      cover=items[0].custom_cover, author=author)

        merged = publish(assembling, merged)
        self._partial_output = None
        result = probe_media(merged)
        expected = sum(i.duration for i in infos if i)

        for item in converted_items:
            self._ui(panel, item, "Done", f"combined into {merged.name}")
        self._log_from_worker(
            f"✓ {merged.name}  —  {human_duration(result.duration)}, "
            f"{result.chapters} chapters, {human_size(result.size)}", "ok")
        if expected > 0:
            self._log_from_worker(
                f"Parts totalled {human_duration(expected)}; the combined file "
                f"reports {human_duration(result.duration)}.", "info")

        # ---- tidy up the intermediates, but only if the result is sound --
        sound = (merged.exists() and result.duration > 0
                 and (expected <= 0 or result.duration >= expected * 0.95))
        removed = 0
        if sound:
            removed = len(converted)
            shutil.rmtree(staging, ignore_errors=True)
            self._log_from_worker(
                f"Cleared the {removed} staged part(s) — {merged.name} is the "
                f"only new file in {OUTPUT_DIR.name}/.", "info")
        else:
            self._log_from_worker(
                "The combined file is shorter than the parts add up to, so every "
                "part was kept. Check the log before deleting anything.", "warn")
            self._rescue_staged(converted, staging)
        shutil.rmtree(build, ignore_errors=True)

        note = (f"{removed} staged part(s) cleared" if removed
                else f"{len(converted)} part(s) kept in {OUTPUT_DIR.name}/")
        summary = (f"Combined {len(converted)} parts → {merged.name} "
                   f"({human_duration(result.duration)}, {note}).")
        if failed or skipped:
            summary += f" {failed} failed, {skipped} skipped."
        self.post(lambda: (self.set_progress(1.0, "100.0%"),
                           self._end_job(summary, "err" if failed else "ok")))

    # --------------------------------------------------- MP3 etc -> M4B
    def start_m4b_conversion(self) -> None:
        """Build one .m4b from the loaded files (using detected cuts if any)."""
        self.start_m4b_combine()

    def start_m4b_combine(self) -> None:
        """Build one .m4b directly from the loaded timeline files.

        Uses detected/edited chapter cuts when present, or one chapter per file
        when no custom cuts have been placed -- eliminating the old two-tab
        split-then-reencode relay.
        """
        clips = list(self.editor_timeline.clips)
        if not clips:
            messagebox.showinfo(
                APP_NAME,
                "Add the .mp3 files that make up the book.\n\nEach file becomes "
                "a chapter automatically, or click Find Chapters to detect "
                "chapter breaks inside the audio.")
            return
        if not FFMPEG:
            messagebox.showerror(APP_NAME, "ffmpeg was not found.")
            return
        items = [QueueItem(path=c.path, info=c.info,
                           custom_cover=self.editor_cover if i == 0 else None)
                 for i, c in enumerate(clips)]
        chapter_parts = None
        if self.editor_marks and all(c.duration > 0 for c in clips):
            pieces = audio_analysis.build_timeline_pieces(
                self.editor_timeline, self.editor_marks)
            if pieces:
                total_dur = self.editor_timeline.total
                chapter_parts = [
                    (p.label, p.duration if p.duration is not None
                     else max(0.0, total_dur - p.start))
                    for p in pieces
                ]
        levels = self.editor_levels
        bitrate = M4B_QUALITY.get(self.mp3_quality_var.get(),
                                  M4B_QUALITY[DEFAULT_M4B_QUALITY])
        title = self.mp3_title_var.get().strip() or suggest_merge_title(items)
        problem = self._m4b_space_problem(items, bitrate, OUTPUT_DIR)
        if problem:
            messagebox.showerror(APP_NAME, f"Not enough disk space.\n\n{problem}")
            self.log(f"M4B build refused — {problem}", "err")
            return
        noun = "file" if len(items) == 1 else "files"
        chap_note = (f"{len(chapter_parts)} chapters"
                     if (chapter_parts and self._editor_has_custom_cuts())
                     else "a chapter per file")
        if not self._begin_job(f"Building one audiobook from {len(items)} {noun}…",
                               "mp3_button"):
            return
        self.log(f"── MP3 → one M4B  ({len(items)} {noun} → “{title}.m4b”, "
                 f"AAC {bitrate}, {chap_note}) ──", "head")
        self._run_job(self._job_to_m4b_combine, items, bitrate,
                      bool(self.mp3_art_var.get()), title,
                      self.mp3_author_var.get(), levels, chapter_parts)

    def _job_to_m4b_combine(self, items: list, bitrate: str, keep_tags: bool,
                            title: str, author: str = "",
                            levels=None, chapter_parts: Optional[list] = None) -> None:
        self._current_panel = None
        self._current_item = None
        self._current_items = list(items)

        missing = [i for i in items if not i.path.exists()]
        if missing:
            self.post(lambda: self._end_job(
                "Cancelled — some of the files are missing.", "err"))
            return

        for item in items:
            if item.info is None:
                item.info = probe_media(item.path)
        unreadable = [i for i in items if not i.info or i.info.duration <= 0]
        if unreadable:
            self.post(lambda: self._end_job(
                f"Cannot combine — {len(unreadable)} file(s) have no readable "
                f"duration, so chapters cannot be placed.", "err"))
            return

        total = sum(i.info.duration for i in items)
        first = items[0].info
        if chapter_parts:
            parts = [(lbl, dur) for lbl, dur in chapter_parts if dur > 0]
        else:
            parts = [((i.info.title or i.path.stem), i.info.duration) for i in items]

        list_file = TEMP_DIR / "m4b_concat_list.txt"
        meta_file = TEMP_DIR / "m4b_chapters.txt"
        write_concat_list(list_file, [i.path for i in items])
        chapters = write_chapter_metadata(
            meta_file, parts, title=title,
            author=(author or "").strip() or (first.author if first else ""),
            album=first.album or title if first else title)
        self._log_from_worker(
            f"Chapter list: {chapters} chapters over {human_duration(total)}", "info")
        for name, duration in parts[:12]:
            self._log_from_worker(f"    {name}  ({human_duration(duration)})", "tool")
        if len(parts) > 12:
            self._log_from_worker(f"    … and {len(parts) - 12} more", "tool")

        output = self._resolve_output(title, ".m4b")
        build = fresh_staging()
        assembling = build / output.name
        self._partial_output = assembling
        self.post(lambda: self.set_status(
            f"Encoding {len(items)} file(s) into one audiobook…"))

        command = [FFMPEG, "-y", "-f", "concat", "-safe", "0",
                   "-i", str(list_file), "-i", str(meta_file),
                   "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        # This path re-encodes to AAC whatever happens, so levelling is free:
        # no extra pass over the audio and no extra generation loss. It runs
        # as a single pass -- measuring a fourteen-hour book first would add
        # half an hour, and loudnorm corrects as it streams.
        chain = (audio_analysis.level_filter(levels)
                 if levels is not None and levels.touches_audio else "")
        if chain:
            command += ["-af", chain]
            self._log_from_worker(
                f"Levelling as it encodes: {levels.summary()}", "info")
        command += ["-c:a", "aac", "-b:a", bitrate,
                    "-movflags", "+faststart", str(assembling)]
        code, output_text = self.runner.run(command, total=total)

        if code != 0:
            for line in output_text.strip().splitlines()[-8:]:
                self._log_from_worker(f"    {line}", "err")
            if "does not match" in output_text.lower() or "Invalid data" in output_text:
                self._log_from_worker(
                    "The files do not share an audio format, which the concat "
                    "demuxer needs. Convert them individually instead, then join "
                    "the results in the Merge Audiobooks tab.", "warn")
            self._partial_output = None
            self._cleanup(list_file)
            self._cleanup(meta_file)
            shutil.rmtree(build, ignore_errors=True)
            self.post(lambda: self._end_job(
                f"Combining failed (exit code {code}) — see the log.", "err"))
            return

        if keep_tags:
            self._tag_m4b(assembling, title, items[0].path,
                          cover=items[0].custom_cover, author=author)

        output = publish(assembling, output)
        self._partial_output = None
        self._cleanup(list_file)
        self._cleanup(meta_file)
        shutil.rmtree(build, ignore_errors=True)
        result = probe_media(output)
        self._log_from_worker(
            f"✓ {output.name}  —  {human_duration(result.duration)}, "
            f"{result.chapters} chapters, {human_size(result.size)}", "ok")
        if result.chapters != chapters:
            self._log_from_worker(
                f"Expected {chapters} chapters but the file reports "
                f"{result.chapters}.", "warn")
        self.post(lambda: (self.set_progress(1.0, "100.0%"), self._end_job(
            f"Built {output.name} — {result.chapters} chapters, "
            f"{human_duration(result.duration)}. Saved in {OUTPUT_DIR.name}/",
            "ok")))

    # --------------------------------------------------------------- merge
    def start_merge(self) -> None:
        items = list(self.merge_queue.items)
        if len(items) < 2:
            messagebox.showinfo(APP_NAME, "Add at least two parts to merge.")
            return

        kinds = {i.kind for i in items}
        if kinds == {"mp3"}:
            mode, suffix = "mp3", ".mp3"
            if not FFMPEG:
                messagebox.showerror(APP_NAME, "ffmpeg was not found.")
                return
        elif kinds <= {"m4b"}:
            mode, suffix = "m4b", ".m4b"
            if not MP4BOX:
                messagebox.showerror(APP_NAME, "MP4Box was not found.\n\nInstall it with:\n"
                                               "brew install gpac")
                return
        else:
            messagebox.showerror(
                APP_NAME,
                "Mixed formats cannot be merged.\n\nQueue only .m4b parts (joined with "
                "MP4Box) or only .mp3 parts (joined with the FFmpeg concat demuxer).")
            return

        title = self.merge_title_var.get().strip() or suggest_merge_title(items)
        problem = self._merge_space_problem(items, mode, OUTPUT_DIR)
        if problem:
            messagebox.showerror(APP_NAME, f"Not enough disk space.\n\n{problem}")
            self.log(f"Merge refused — {problem}", "err")
            return
        if not self._begin_job(f"Merging {len(items)} parts…", "merge_button"):
            return
        self.merge_queue.reset_statuses()
        self.log(f"── Merge {len(items)} × {mode.upper()} → “{title}{suffix}” ──", "head")
        self._run_job(self._job_merge, items, mode, suffix, title,
                      self.merge_author_var.get())

    def _job_merge(self, items: list, mode: str, suffix: str, title: str,
                   author: str = "") -> None:
        panel = self.merge_queue
        self._current_panel = panel
        self._current_item = None
        self._current_items = list(items)

        missing = [i for i in items if not i.path.exists()]
        if missing:
            for item in missing:
                self._ui(panel, item, "Failed", "file no longer exists")
            self.post(lambda: self._end_job("Merge aborted — some parts are missing.", "err"))
            return

        for item in items:
            self._ui(panel, item, "Merging", "queued for merge")
            if item.info is None:
                item.info = probe_media(item.path)

        total = sum((i.info.duration if i.info else 0.0) for i in items)
        chapters_in = sum((i.info.chapters if i.info else 0) for i in items)
        output = self._resolve_output(title, suffix)
        build = fresh_staging()
        assembling = build / output.name
        self._partial_output = assembling
        self._scale_progress(0, 1)

        if mode == "m4b":
            cmd = [MP4BOX]
            for item in items:
                cmd += ["-cat", str(item.path)]
            cmd += ["-new", str(assembling)]
            self.post(lambda: (self.set_status(f"MP4Box: joining {len(items)} parts…"),
                               self._set_indeterminate(True)))
            code, output_text = self.runner.run(cmd)
            self.post(lambda: self._set_indeterminate(False))
        else:
            list_file = TEMP_DIR / "merge_list.txt"
            with open(list_file, "w", encoding="utf-8") as handle:
                for item in items:
                    escaped = str(item.path.resolve()).replace("'", "'\\''")
                    handle.write(f"file '{escaped}'\n")
            self._log_from_worker(f"Concat list: {list_file}", "info")
            self.post(lambda: self.set_status(
                f"FFmpeg concat: joining {len(items)} parts…"))
            code, output_text = self.runner.run(
                [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                 "-c", "copy", "-map_metadata", "0", "-id3v2_version", "3",
                 str(assembling)], total=total)
            self._cleanup(list_file)

        if code != 0:
            for item in items:
                self._ui(panel, item, "Failed", "merge failed")
            for line in output_text.strip().splitlines()[-8:]:
                self._log_from_worker(f"    {line}", "err")
            self._cleanup(assembling)
            shutil.rmtree(build, ignore_errors=True)
            self._partial_output = None
            self.post(lambda: self._end_job(
                f"Merge failed (exit code {code}) — see the log.", "err"))
            return

        # MP4Box keeps the audio and chapters but strips artwork and tags.
        if mode == "m4b":
            self._tag_m4b(assembling, title, items[0].path,
                          cover=items[0].custom_cover, author=author)

        output = publish(assembling, output)
        shutil.rmtree(build, ignore_errors=True)
        self._partial_output = None
        result = probe_media(output)
        note = f"merged into {output.name}"
        for item in items:
            self._ui(panel, item, "Done", note)
        self._log_from_worker(
            f"✓ {output.name}  —  {human_duration(result.duration)}, "
            f"{result.chapters} chapters, {human_size(result.size)}", "ok")
        if chapters_in and result.chapters < chapters_in:
            self._log_from_worker(
                f"Note: parts contained {chapters_in} chapter markers, the merged file "
                f"reports {result.chapters}.", "warn")
        expected = human_duration(total)
        self._log_from_worker(f"Expected total runtime {expected}; "
                              f"merged file reports {human_duration(result.duration)}.",
                              "info")
        self.post(lambda: (self.set_progress(1.0, "100.0%"),
                           self._end_job(f"Merge complete → {output.name}", "ok")))

    # ---------------------------------------------- quick lossless M4B re-tag
    def _merge_retag_target(self) -> Optional[QueueItem]:
        """The single .m4b/.m4a row to update with Save Tags & Cover, or None."""
        panel = getattr(self, "merge_queue", None)
        if panel is None:
            return None
        chosen = panel.selected
        if chosen is None and len(panel.items) == 1:
            chosen = panel.items[0]
        if chosen is not None and chosen.kind == "m4b":
            return chosen
        return None

    def start_m4b_retag(self) -> None:
        """Losslessly update title, author, and cover art on one .m4b/.m4a."""
        item = self._merge_retag_target()
        if item is None:
            messagebox.showinfo(
                APP_NAME,
                "Add or select an .m4b file in the list to update its title, "
                "author, or cover art.")
            return
        if not ATOMICPARSLEY:
            messagebox.showerror(
                APP_NAME,
                "AtomicParsley was not found — it is what writes .m4b tags and "
                "cover art.\n\nInstall it with:\nbrew install atomicparsley")
            return
        try:
            size = item.path.stat().st_size
        except OSError:
            size = 0
        problem = self._space_problem(
            size, OUTPUT_DIR, same_disk_factor=2.0,
            reason="the updated audiobook plus temporary tagging space")
        if problem:
            messagebox.showerror(APP_NAME, f"Not enough disk space.\n\n{problem}")
            self.log(f"Save tags refused — {problem}", "err")
            return
        title = (self.merge_title_var.get().strip()
                 or (item.info.title if item.info and item.info.title
                     else item.path.stem))
        author = self.merge_author_var.get().strip()
        if not self._begin_job(f"Updating tags & cover for {item.path.name}…",
                               "merge_retag_button"):
            return
        self.merge_queue.reset_statuses()
        self.log(f"── Save Tags & Cover ({item.path.name} → “{title}.m4b”) ──",
                 "head")
        self._run_job(self._job_m4b_retag, item, title, author)

    def _job_m4b_retag(self, item: QueueItem, title: str,
                       author: str = "") -> None:
        panel = self.merge_queue
        self._current_panel = panel
        self._current_item = item
        if not item.path.exists():
            self._ui(panel, item, "Failed", "file no longer exists")
            self.post(lambda: self._end_job(
                f"Cancelled — {item.name} no longer exists.", "err"))
            return
        self._ui(panel, item, "Tagging", "copying to staging…")
        suffix = item.path.suffix.lower() if item.path.suffix.lower() in M4B_EXTS else ".m4b"
        output = self._resolve_output(title, suffix)
        build = fresh_staging()
        assembling = build / output.name
        self._partial_output = assembling
        try:
            shutil.copy2(item.path, assembling)
        except OSError as exc:
            shutil.rmtree(build, ignore_errors=True)
            self._partial_output = None
            self._ui(panel, item, "Failed", str(exc))
            self.post(lambda: self._end_job(
                f"Could not copy {item.name}: {exc}", "err"))
            return

        self.runner.check_cancel()
        self._ui(panel, item, "Tagging", "writing tags & cover…")
        info = probe_media(item.path)
        # If the user explicitly renamed a standalone book, keep the album tag
        # aligned with the new title so Apple Books reflects the rename; keep
        # a distinct multi-part album tag intact per Apple Books grouping rules.
        rename_album = bool(
            title and (not info.album or info.album == info.title))
        ok = self._tag_m4b(
            assembling, title, item.path, cover=item.custom_cover,
            author=author, album=(title if rename_album else None))
        if not ok:
            self._cleanup(assembling)
            shutil.rmtree(build, ignore_errors=True)
            self._partial_output = None
            self._ui(panel, item, "Failed", "could not write tags")
            self.post(lambda: self._end_job(
                f"Could not update tags on {item.name} — see the log.", "err"))
            return

        output = publish(assembling, output)
        shutil.rmtree(build, ignore_errors=True)
        self._partial_output = None
        result = probe_media(output)
        item.output = output
        self._ui(panel, item, "Done", f"saved → {output.name}")
        self._log_from_worker(
            f"✓ {output.name}  —  tags & cover updated losslessly "
            f"({human_duration(result.duration)}, {result.chapters} chapters, "
            f"{human_size(result.size)})", "ok")
        self.post(lambda: (
            self.set_progress(1.0, "100.0%"),
            self._end_job(
                f"Saved tags & cover → {output.name} in {OUTPUT_DIR.name}/",
                "ok")))

    def _tag_m4b(self, target: Path, title: str, source: Path,
                 cover: Optional[Path] = None, author: str = "",
                 album: Optional[str] = None) -> bool:
        """Give an .m4b its cover art, book metadata and audiobook flag.

        MP4Box -cat keeps the audio and chapter markers but drops the cover
        image and every text tag, and ffmpeg cannot carry an MP3's embedded
        artwork into an .m4b, so both are restored here from `source`.
        """
        if not ATOMICPARSLEY:
            self._log_from_worker(
                "AtomicParsley is missing — the joined file has no cover art or "
                "title tags.", "warn")
            return False

        self.post(lambda: self.set_status("Writing cover art and metadata…"))
        info = probe_media(source)
        supplied = cover is not None and Path(cover).exists()
        if cover is not None and not supplied:
            self._log_from_worker(
                f"The replacement cover for {target.name} is missing — using the "
                f"source file's own artwork instead.", "err")
        if not supplied:
            cover = extract_cover(source, TEMP_DIR / "work_merged_cover.jpg",
                                  self.runner, self._log_from_worker)

        cmd = [ATOMICPARSLEY, str(target)]
        written = []
        if cover:
            cmd += ["--artwork", str(cover)]
            written.append("cover art")
        cmd += ["--title", title]
        written.append("title")
        artist = (author or "").strip() or info.author
        if artist:
            cmd += ["--artist", artist]
            written.append("author")
        cmd += ["--album", album if album is not None else (info.album or title)]
        cmd += ["--genre", "Audiobook"]
        cmd += ["--stik", "Audiobook"]          # shows up as a book, not music
        if info.year.isdigit() and 1900 <= int(info.year) <= 2100:
            cmd += ["--year", info.year]
        cmd += ["--overWrite"]

        code, output_text = self.runner.run(cmd)
        if code == 0:
            self._log_from_worker(
                f"Wrote {', '.join(written)} to {target.name}"
                + (f" — “{title}” by {artist}" if artist
                   else f" — “{title}”"), "info")
        else:
            self._log_from_worker(
                "Could not write metadata to the joined file (the audio itself is "
                "fine).", "warn")
            for line in output_text.strip().splitlines()[-4:]:
                self._log_from_worker(f"    {line}", "warn")
        if not supplied:
            self._cleanup(cover)
        return code == 0

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _cleanup(path: Optional[Path]) -> None:
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _diagnose_ffmpeg(output_text: str, activation: str,
                         voucher: bool = False) -> str:
        low = (output_text or "").lower()
        if "invalid data found" in low or "error retrieving" in low:
            if voucher:
                return "decryption failed — the .voucher key/iv does not match this file"
            if activation:
                return f"decryption failed — activation bytes {activation} look wrong"
            return "the file could not be read (corrupt or not really audio)"
        if "codec not currently supported in container" in low:
            return "that audio codec cannot go into this container"
        if "no such file" in low:
            return "input file could not be read"
        if "permission denied" in low:
            return "permission denied writing the output"
        if "activation_bytes" in low and "not found" in low:
            return "this ffmpeg build does not support -activation_bytes"
        if "no space left" in low:
            return "the disk is full"
        return "ffmpeg reported an error — see the log"

    def _finish(self, done: int, failed: int, skipped: int, total: int) -> None:
        parts = [f"{done} converted"]
        if failed:
            parts.append(f"{failed} failed")
        if skipped:
            parts.append(f"{skipped} skipped")
        level = "ok" if (done and not failed) else ("err" if failed else "warn")
        summary = f"Finished — {', '.join(parts)} of {total}. Saved in {OUTPUT_DIR.name}/"
        self.post(lambda: (self.set_progress(1.0, "100.0%"),
                           self._end_job(summary, level)))

    # -------------------------------------------------------------- close
    def on_close(self) -> None:
        if self.busy:
            if not messagebox.askyesno(
                    APP_NAME, "A conversion is still running.\n\nStop it and quit?"):
                return
            self.runner.request_cancel()
        self._closing = True
        self.sleep_guard.release()
        for timer in self._timers:
            try:
                self.after_cancel(timer)
            except Exception:
                pass
        self._timers.clear()
        try:
            self.meta_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        # scratch artwork (including replacement covers) is per-session only
        for leftover in TEMP_DIR.glob("*"):
            try:
                if leftover.is_dir():
                    shutil.rmtree(leftover, ignore_errors=True)
                else:
                    leftover.unlink()
            except OSError:
                pass
        self.log_panel.dispose()
        self.destroy()


# "book" is deliberately absent -- real titles contain it ("Book Three of ...")
_PART_WORDS = r"(?:part|pt\.?|vol\.?|volume|disc|disk|cd)"


def _strip_part_marker(text: str) -> str:
    """Remove a part number from a title, trailing or mid-string.

    'The Hobbit, Part 03'                      -> 'The Hobbit'
    'Oathbringer Part 1: Book Three of ...'    -> 'Oathbringer: Book Three of ...'
    """
    trailing = re.sub(
        r"[\s\-_,]*(?:\(|\[)?\s*" + _PART_WORDS + r"?"
        r"\s*0*\d{1,3}\s*(?:of\s*0*\d{1,3})?\s*(?:\)|\])?\s*$",
        "", text, flags=re.IGNORECASE).strip(" -_,")
    if trailing and trailing != text.strip(" -_,"):
        return trailing
    inline = re.sub(r"\s*\b" + _PART_WORDS + r"\s*0*\d{1,3}\b\s*(?:of\s*0*\d{1,3})?",
                    " ", text, flags=re.IGNORECASE)
    inline = re.sub(r"\s+([:;,])", r"\1", inline)
    inline = re.sub(r"\s{2,}", " ", inline).strip(" -_,:;")
    return inline if inline != text else text


def _title_from_common_parts(stems: list) -> str:
    """What the filenames agree on, with the differing number taken out.

    Audible is inconsistent about where the number goes -- sometimes it trails
    the title, sometimes it sits in the middle
    ('OathbringerPart3BookThreeoftheStormlightArchive_ep6') -- but across two or
    more parts the number is simply the piece that differs.
    """
    prefix = os.path.commonprefix(stems)
    suffix = os.path.commonprefix([stem[::-1] for stem in stems])[::-1]
    shortest = min(len(stem) for stem in stems)
    if len(prefix) + len(suffix) > shortest:          # halves overlap
        suffix = suffix[len(prefix) + len(suffix) - shortest:]
    middles = [stem[len(prefix):len(stem) - len(suffix)] if suffix
               else stem[len(prefix):] for stem in stems]
    if not all(re.fullmatch(r"0*\d{1,3}", m) for m in middles):
        return ""                                     # not a clean numeric split
    head = re.sub(r"[\s\-_,]*" + _PART_WORDS + r"[\s\-_,]*$", "", prefix,
                  flags=re.IGNORECASE).strip(" -_,")
    tail = suffix.strip(" -_,")
    joiner = " " if (" " in head or " " in tail) else ""
    title = re.sub(r"\s{2,}", " ", f"{head}{joiner}{tail}".strip())
    return title if len(title) >= 3 else ""


def suggest_merge_title(items: list) -> str:
    """Guess the finished book's title from the queued parts.

    The parts' shared album tag is the best answer -- Audible fills it with the
    book title and leaves the part number out. Only when that is unavailable
    does this fall back to comparing filenames.
    """
    if not items:
        return ""
    probed = [i for i in items if i.info]
    if probed and len(probed) == len(items):
        albums = {(i.info.album or "").strip() for i in probed}
        if len(albums) == 1:
            album = albums.pop()
            if len(album) >= 3:
                return sanitize_filename(album)
        titles = [(i.info.title or "").strip() for i in probed]
        if all(titles):
            stripped = _strip_part_marker(titles[0])
            if len(stripped) >= 3:
                return sanitize_filename(stripped)
    stems = [i.path.stem for i in items]
    if len(stems) > 1:
        shared = _title_from_common_parts(stems)
        if shared:
            return sanitize_filename(shared)
    return sanitize_filename(_strip_part_marker(stems[0]) or stems[0])


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _show_startup_error(title: str, message: str) -> None:
    """Show a native critical error box before Tk is up."""
    if IS_WINDOWS:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
        except Exception:
            pass
        return
    try:
        subprocess.run([
            "osascript", "-e",
            f'display alert "{_applescript_quote(title)}" message '
            f'"{_applescript_quote(message)}" as critical'])
    except Exception:
        pass


def main() -> int:
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _show_startup_error(
            APP_NAME, f"Cannot use the output folder {OUTPUT_DIR}: {exc}"
        )
        return 1
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")
    try:
        app = ToolkitApp()
    except Exception:
        traceback.print_exc()
        _show_startup_error(
            f"{APP_NAME} could not start",
            traceback.format_exc(limit=3)[-400:],
        )
        return 1
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
