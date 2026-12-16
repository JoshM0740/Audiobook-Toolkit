#!/usr/bin/env python3
"""Verify the Windows build: self-contained tools, real media pipeline, and GUI boot.

Runs on the Windows build machine after PyInstaller freezes the app and bundles
all five CLI tools. Exits non-zero if any tool is missing a DLL in a stripped
environment, if conversion/tagging/merging fails, or if the Tk window fails to
construct cleanly on Windows.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

SRC = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SRC))


def check(label: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"  [PASS] {label}")
    else:
        print(f"  [FAIL] {label}" + (f" -- {detail}" if detail else ""))
        raise SystemExit(1)


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: verify_windows.py <frozen_app_dir>")
        return 2

    app_dir = Path(sys.argv[1]).resolve()
    tools_bin = app_dir / "tools" / "bin"
    exe = app_dir / "Audiobook Toolkit.exe"

    print(f"==> Verifying Windows bundle at {app_dir}")
    check("Audiobook Toolkit.exe exists", exe.is_file(), str(exe))
    check("READ ME FIRST.txt is shipped inside the app folder",
          (app_dir / "READ ME FIRST.txt").is_file())

    # Strip PATH down to bare System32 so missing DLLs fail here instead of on
    # a friend's fresh Windows PC.
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    bare_env = {
        "PATH": os.path.join(sysroot, "System32"),
        "SystemRoot": sysroot,
        "WINDIR": sysroot,
        "TEMP": os.environ.get("TEMP", tempfile.gettempdir()),
        "TMP": os.environ.get("TMP", tempfile.gettempdir()),
    }

    for name in ("ffmpeg.exe", "ffprobe.exe", "AtomicParsley.exe",
                 "MP4Box.exe", "whisper-cli.exe"):
        binary = tools_bin / name
        check(f"{name} is bundled inside tools/bin", binary.is_file(), str(binary))
        probe = [str(binary)]
        if name == "whisper-cli.exe":
            probe += ["-h"]
        elif name != "AtomicParsley.exe":
            probe += ["-version"]
        res = subprocess.run(
            probe, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            env=bare_env, stdin=subprocess.DEVNULL,
        )
        combined = (res.stdout + res.stderr).strip()
        # AtomicParsley prints help with exit 0 or 1; whisper-cli -h exits 0.
        ok = bool(combined) and res.returncode in (0, 1)
        check(f"{name} runs standalone with stripped PATH", ok,
              f"rc={res.returncode} out={combined[:200]}")

    # Verify ffmpeg supports Audible decryption flags
    ff = str(tools_bin / "ffmpeg.exe")
    ff_help = subprocess.run(
        [ff, "-h", "demuxer=mov"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=bare_env,
    )
    demux_text = ff_help.stdout + ff_help.stderr
    check("ffmpeg supports -activation_bytes (.aax)",
          "activation_bytes" in demux_text)
    check("ffmpeg supports -audible_key / -audible_iv (.aaxc)",
          "audible_key" in demux_text and "audible_iv" in demux_text)

    # Put ONLY the bundled tools ahead of bare PATH, isolate app dir, and test
    # the real Python modules & media pipeline end-to-end.
    work = Path(tempfile.mkdtemp(prefix="toolkit-win-verify-"))
    try:
        os.environ["AAX_TOOLKIT_DIR"] = str(work)
        os.environ["AAX_TOOLKIT_NO_NOTIFY"] = "1"
        os.environ["PATH"] = str(tools_bin) + os.pathsep + os.environ.get("PATH", "")

        import aax_converter_app as app
        import audio_analysis as analysis
        import advanced_editor as editor

        check("IS_WINDOWS is True on Windows", app.IS_WINDOWS)
        check("HAND_CURSOR uses hand2 on Windows", app.HAND_CURSOR == "hand2",
              app.HAND_CURSOR)
        check("MONO_FONT uses Consolas on Windows", app.MONO_FONT == "Consolas",
              app.MONO_FONT)
        check("no-window subprocess flag is set on Windows",
              "creationflags" in app._no_window_kwargs())
        check("FFMPEG resolves to bundled tools/bin",
              bool(app.FFMPEG) and Path(app.FFMPEG).resolve().parent == tools_bin,
              str(app.FFMPEG))
        check("FFPROBE resolves to bundled tools/bin",
              bool(app.FFPROBE) and Path(app.FFPROBE).resolve().parent == tools_bin,
              str(app.FFPROBE))
        check("ATOMICPARSLEY resolves to bundled tools/bin",
              bool(app.ATOMICPARSLEY) and Path(app.ATOMICPARSLEY).resolve().parent == tools_bin,
              str(app.ATOMICPARSLEY))
        check("MP4BOX resolves to bundled tools/bin",
              bool(app.MP4BOX) and Path(app.MP4BOX).resolve().parent == tools_bin,
              str(app.MP4BOX))
        check("whisper-cli resolves to bundled tools/bin",
              bool(analysis.tool("whisper-cli"))
              and Path(analysis.tool("whisper-cli")).resolve().parent == tools_bin,
              str(analysis.tool("whisper-cli")))

        # Generate two short synthetic MP3s and run real M4B build, cover
        # injection, MP4Box merge, ffprobe check, and audio_analysis envelope.
        mp3_1 = work / "ch1.mp3"
        mp3_2 = work / "ch2.mp3"
        for idx, dest in enumerate((mp3_1, mp3_2), start=1):
            r = subprocess.run(
                [ff, "-y", "-f", "lavfi", "-i", f"sine=frequency={330 * idx}:duration=2",
                 "-c:a", "libmp3lame", "-q:a", "4", str(dest)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            check(f"synthetic MP3 {idx} generated", r.returncode == 0 and dest.is_file(),
                  r.stderr[-200:])

        info1 = app.probe_media(mp3_1)
        check("probe_media reads MP3 duration on Windows",
              1.5 <= info1.duration <= 2.5, str(info1))

        # Build an M4B via concat + ffmetadata + AAC encode
        concat_txt = work / "concat.txt"
        meta_txt = work / "meta.txt"
        app.write_concat_list(concat_txt, [mp3_1, mp3_2])
        check("concat list uses forward slashes on Windows",
              "\\" not in concat_txt.read_text(encoding="utf-8"),
              concat_txt.read_text(encoding="utf-8"))
        app.write_chapter_metadata(
            meta_txt, [("Chapter 1", 2.0), ("Chapter 2", 2.0)],
            title="Windows Test Book", author="Test Author",
        )
        m4b_1 = work / "book_part1.m4b"
        r = subprocess.run(
            [ff, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
             "-i", str(meta_txt), "-map", "0:a", "-map_metadata", "1",
             "-map_chapters", "1", "-c:a", "aac", "-b:a", "64k", "-f", "mp4",
             str(m4b_1)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        check("ffmpeg builds M4B from concat list + chapters",
              r.returncode == 0 and m4b_1.is_file(), r.stderr[-300:])

        # Inject cover art with AtomicParsley
        cover = work / "cover.jpg"
        Image.new("RGB", (300, 300), (124, 58, 237)).save(cover, format="JPEG")
        r = subprocess.run(
            [app.ATOMICPARSLEY, str(m4b_1), "--artwork", str(cover),
             "--title", "Windows Test Book", "--artist", "Test Author",
             "--overWrite"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        check("AtomicParsley injects cover and tags on Windows",
              r.returncode == 0, (r.stdout + r.stderr)[-300:])

        probed_m4b = app.probe_media(m4b_1)
        check("probe_media sees chapters, tags, and cover art",
              probed_m4b.chapters == 2 and probed_m4b.has_cover
              and probed_m4b.title == "Windows Test Book",
              str(probed_m4b))

        # Lossless merge with MP4Box
        m4b_2 = work / "book_part2.m4b"
        shutil.copy2(m4b_1, m4b_2)
        merged = work / "merged.m4b"
        r = subprocess.run(
            [app.MP4BOX, "-cat", str(m4b_1), "-cat", str(m4b_2),
             "-new", str(merged)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        check("MP4Box losslessly merges two M4B files on Windows",
              r.returncode == 0 and merged.is_file(),
              (r.stdout + r.stderr)[-300:])
        probed_merged = app.probe_media(merged)
        check("merged M4B keeps combined duration and chapters",
              probed_merged.duration >= 7.0 and probed_merged.chapters >= 4,
              str(probed_merged))

        # Test audio_analysis envelope reading
        env_data = analysis.read_envelope(mp3_1)
        check("audio_analysis.read_envelope decodes audio on Windows",
              len(env_data.values) >= 20, f"len={len(env_data.values)}")

        # Test SleepGuard Windows SetThreadExecutionState path
        guard = app.SleepGuard()
        check("SleepGuard acquires on Windows", guard.acquire() and guard.active)
        guard.release()
        check("SleepGuard releases cleanly on Windows", not guard.active)

        # Boot the real Tk / CustomTkinter / tkinterdnd2 window on Windows!
        import customtkinter as ctk
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")
        win = app.ToolkitApp()
        try:
            win.withdraw()
            win.update_idletasks()
            check("ToolkitApp constructs cleanly on Windows",
                  win.winfo_exists() == 1)
            check("tkinterdnd2 initialized cleanly on Windows",
                  bool(getattr(win, "TkdndVersion", None)))
            win.apply_theme("Teal", persist=False)
            check("theme switching works on Windows", win.theme_name == "Teal")
            win.log_panel.open()
            win.update_idletasks()
            win.log_panel.close()
            check("log pop-out opens and closes on Windows", True)
        finally:
            win.on_close()
            try:
                win.destroy()
            except Exception:
                pass
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("==> All Windows verification checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
