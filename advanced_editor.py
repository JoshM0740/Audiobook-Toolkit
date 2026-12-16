#!/usr/bin/env python3
"""The Advanced Editor: see inside an audio file, cut it into chapters.

Built for the case where one .mp3 holds several chapters and the boundaries are
somewhere in the middle. The waveform is there so a boundary can be nudged by
eye, and every marker can be previewed before anything is written.

Nothing in here touches Tk from a worker thread: analysis runs in the
background and hands results back through the app's post() bridge.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import customtkinter as ctk
import tkinter
from PIL import Image, ImageDraw, ImageTk

import audio_analysis as analysis

_UI_FONT = "SF Pro Text" if sys.platform == "darwin" else "Segoe UI"
_MONO_FONT = "Menlo" if sys.platform == "darwin" else "Consolas"
_HAND_CURSOR = "pointinghand" if sys.platform == "darwin" else "hand2"


@dataclass
class View:
    """What the waveform draws: the whole loaded set as one recording.

    Chapters routinely run across a file boundary, so the editor works on the
    files laid end to end rather than one at a time. `joins` is where one file
    stops and the next starts, drawn so it is obvious a cut is near a seam.
    """
    duration: float = 0.0
    envelope: Optional[analysis.Envelope] = None
    pauses: list = field(default_factory=list)
    marks: list = field(default_factory=list)      # analysis.Candidate
    joins: list = field(default_factory=list)
    names: list = field(default_factory=list)
    #: The window this view shows, in timeline seconds. Editing one file just
    #: narrows the window -- marks are always stored against the whole
    #: timeline, so switching between the two views never moves a cut.
    start: float = 0.0
    path: Optional[Path] = None                    # cache key for the picture

    @property
    def name(self) -> str:
        return ", ".join(self.names) if self.names else "nothing loaded"


def render_wave(width: int, height: int, colours: dict,
                envelope, start: float, duration: float,
                pauses: Optional[list] = None) -> Image.Image:
    """The loudness of a window of audio, as a picture.

    Shared by the whole-timeline waveform and the per-chapter strips, so the
    two always look like the same instrument.
    """
    width = max(1, int(width))
    height = max(8, int(height))
    image = Image.new("RGB", (width, height), colours["panel2_rgb"])
    draw = ImageDraw.Draw(image)
    middle = height / 2
    if envelope is None or not envelope.values or duration <= 0:
        draw.line([(0, middle), (width, middle)], fill=colours["muted_rgb"])
        return image

    floor = envelope.noise_floor
    ceiling = max(envelope.speech_level + 6.0, floor + 12.0)
    span = max(1.0, ceiling - floor)

    def x_of(seconds: float) -> float:
        return (seconds - start) / duration * width

    for pause in (pauses or []):
        x0, x1 = x_of(pause.start), x_of(pause.end)
        if x1 - x0 >= 1 and x1 > 0 and x0 < width:
            draw.rectangle([max(0, x0), 0, min(width, x1), height],
                           fill=colours["pause_rgb"])

    # which envelope buckets this window covers
    first = max(0, int(start / envelope.hop))
    last = min(len(envelope.values), int((start + duration) / envelope.hop))
    covered = envelope.values[first:last] or envelope.values
    per_pixel = max(1, len(covered) // width)
    quiet = colours.get("wave_dim_rgb", colours["wave_rgb"])
    for x in range(width):
        chunk = covered[x * per_pixel:(x + 1) * per_pixel]
        if not chunk:
            break
        def scaled(level):
            fraction = max(0.0, min(1.0, (level - floor) / span))
            return fraction * (middle - 2)
        peak, mean = scaled(max(chunk)), scaled(sum(chunk) / len(chunk))
        draw.line([(x, middle - peak), (x, middle + peak)], fill=quiet)
        draw.line([(x, middle - mean), (x, middle + mean)],
                  fill=colours["wave_rgb"])
    return image


class Waveform(ctk.CTkFrame):
    """The loudness of a file drawn end to end, with the chapter cuts on top.

    Clicking empty space adds a cut, dragging one moves it, and clicking an
    existing one selects it. The picture is redrawn from the envelope rather
    than scrolled, so it always shows the whole file -- which is the view you
    want when hunting for the boundary you missed.
    """

    HEIGHT = 132
    RULER = 18

    def __init__(self, master, colours: dict,
                 on_add: Callable, on_move: Callable, on_select: Callable,
                 on_scrub: Optional[Callable] = None):
        super().__init__(master, fg_color=colours["panel2"], corner_radius=10)
        self.colours = colours
        self.on_add, self.on_move, self.on_select = on_add, on_move, on_select
        self.on_scrub = on_scrub
        self.loaded: Optional[Loaded] = None
        self.selected: Optional[int] = None       # index into loaded.marks
        self._wave_photo = None
        self._wave_key = None
        self._playhead: Optional[float] = None
        #: chapters found so far during a scan, drawn as they appear
        self._scan_found: list = []
        self._scanned_to: Optional[float] = None
        self._dragging: Optional[int] = None
        self._width = 1

        self.canvas = tkinter.Canvas(
            self, height=self.HEIGHT + self.RULER, highlightthickness=0,
            bd=0, bg=colours["panel2"])
        self.canvas.pack(fill="both", expand=True, padx=8, pady=8)
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", self._on_double)

    # -- geometry ---------------------------------------------------------
    def _x_for(self, seconds: float) -> float:
        if not self.loaded or self.loaded.duration <= 0:
            return 0.0
        return ((seconds - self.loaded.start) / self.loaded.duration
                * max(1, self._width))

    def _time_for(self, x: float) -> float:
        if not self.loaded or self.loaded.duration <= 0:
            return 0.0
        span = x / max(1, self._width) * self.loaded.duration
        return max(self.loaded.start,
                   min(self.loaded.start + self.loaded.duration,
                       self.loaded.start + span))

    # -- events -----------------------------------------------------------
    def _on_resize(self, event) -> None:
        if abs(event.width - self._width) > 2:
            self._width = max(1, event.width)
            self.redraw(wave_dirty=True)

    def _mark_near(self, x: float, tolerance: int = 7) -> Optional[int]:
        if not self.loaded:
            return None
        best, best_gap = None, tolerance + 1
        window_end = self.loaded.start + self.loaded.duration
        for index, mark in enumerate(self.loaded.marks):
            if not (self.loaded.start - 0.01 <= mark.time <= window_end + 0.01):
                continue
            gap = abs(self._x_for(mark.time) - x)
            if gap < best_gap:
                best, best_gap = index, gap
        return best if best_gap <= tolerance else None

    def _on_press(self, event) -> None:
        if not self.loaded:
            return
        hit = self._mark_near(event.x)
        if hit is not None:
            self.selected = hit
            self._dragging = hit
            self.on_select(hit)
        elif self.on_scrub:
            self.on_scrub(self._time_for(event.x))
        self.redraw()

    def _on_drag(self, event) -> None:
        if self._dragging is None or not self.loaded:
            return
        self.loaded.marks[self._dragging].time = self._time_for(event.x)
        self.redraw()

    def _on_release(self, event) -> None:
        if self._dragging is not None:
            self.on_move(self._dragging, self._time_for(event.x))
            self._dragging = None

    def _on_double(self, event) -> None:
        """Double-click empty space to add a cut there."""
        if not self.loaded or self._mark_near(event.x) is not None:
            return
        self.on_add(self._time_for(event.x))

    # -- drawing ----------------------------------------------------------
    def show(self, loaded: Optional[Loaded], selected: Optional[int] = None,
             preserve_state: bool = False) -> None:
        self.loaded = loaded
        self.selected = selected
        if loaded is None or not preserve_state:
            self._playhead = None
            self._scan_found = []
            self._scanned_to = None
        # Rely on the cache key in redraw() instead of forcing wave_dirty=True:
        # adding/moving cuts or updating chapter titles must not re-render a
        # multi-hour waveform image on the UI thread.
        self.redraw(wave_dirty=False)

    def _render(self, width: int) -> Image.Image:
        loaded = self.loaded
        return render_wave(
            width, self.HEIGHT, self.colours,
            None if loaded is None else loaded.envelope,
            0.0 if loaded is None else loaded.start,
            0.0 if loaded is None else loaded.duration,
            [] if loaded is None else loaded.pauses)

    def redraw(self, wave_dirty: bool = False) -> None:
        """Redraw. The wave itself is only re-rendered when it has to be.

        Dragging a marker must not re-render 30,000 envelope buckets, so the
        picture is cached against the audio window, size and colours and only
        the marker lines are rebuilt as canvas items.
        """
        width = max(1, self._width)
        env_len = (len(self.loaded.envelope.values)
                   if self.loaded and self.loaded.envelope else 0)
        key = (tuple(self.loaded.names) if self.loaded else (), width,
               self.HEIGHT,
               round(self.loaded.start, 2) if self.loaded else 0,
               round(self.loaded.duration, 2) if self.loaded else 0,
               env_len,
               len(self.loaded.pauses) if self.loaded else 0,
               self.colours.get("panel2"), self.colours.get("wave"))
        if wave_dirty or key != self._wave_key or self._wave_photo is None:
            image = self._render(width)
            self._wave_photo = ImageTk.PhotoImage(image, master=self.canvas)
            self._wave_key = key
            self.canvas.delete("wave")
            self.canvas.create_image(0, 0, anchor="nw", image=self._wave_photo,
                                     tags="wave")
            self.canvas.tag_lower("wave")
            self.canvas.delete("ruler")
            self._draw_ruler()

        self.canvas.delete("mark")
        if not self.loaded:
            return
        for join in self.loaded.joins:
            x = self._x_for(join)
            self.canvas.create_line(x, 0, x, self.HEIGHT,
                                    fill=self.colours["text"], width=1,
                                    dash=(2, 4), tags="mark")
            self.canvas.create_text(x + 3, self.HEIGHT - 8, anchor="w",
                                    text="file join", tags="mark",
                                    fill=self.colours["muted"],
                                    font=(_UI_FONT, 8))
        window_end = self.loaded.start + self.loaded.duration
        for index, mark in enumerate(self.loaded.marks):
            if not (self.loaded.start - 0.01 <= mark.time <= window_end + 0.01):
                continue
            x = self._x_for(mark.time)
            chosen = index == self.selected
            colour = self.colours["accent"] if chosen else self.colours["mark"]
            self.canvas.create_line(x, 0, x, self.HEIGHT, fill=colour,
                                    width=3 if chosen else 2, tags="mark")
            self.canvas.create_polygon(x - 5, 0, x + 5, 0, x, 9, fill=colour,
                                       outline=colour, tags="mark")
        # how far the listening has reached, and what it has found on the way
        if self._scanned_to is not None:
            x = self._x_for(self._scanned_to)
            self.canvas.create_rectangle(
                0, self.HEIGHT - 3, max(0, x), self.HEIGHT,
                fill=self.colours["accent"], outline="", tags="mark")
        for found in self._scan_found:
            x = self._x_for(found)
            self.canvas.create_line(x, 0, x, self.HEIGHT,
                                    fill=self.colours["found"], width=2,
                                    tags="mark")
        if self._playhead is not None:
            x = self._x_for(self._playhead)
            self.canvas.create_line(x, 0, x, self.HEIGHT,
                                    fill=self.colours["text"], width=1,
                                    dash=(3, 3), tags="mark")

    def set_playhead(self, seconds: Optional[float]) -> None:
        self._playhead = seconds
        self.redraw()

    def set_scan(self, reached: Optional[float], found: Optional[list] = None
                 ) -> None:
        """Show how far a scan has listened, and what it has found."""
        self._scanned_to = reached
        if found is not None:
            self._scan_found = list(found)
        self.redraw()

    def _draw_ruler(self) -> None:
        if not self.loaded or self.loaded.duration <= 0:
            return
        top = self.HEIGHT
        total = self.loaded.duration
        for step in (15, 30, 60, 120, 300, 600, 1800, 3600):
            if total / step <= 12:
                break
        seconds = (int(self.loaded.start / step) + 1) * step
        while seconds < self.loaded.start + total:
            x = self._x_for(seconds)
            self.canvas.create_line(x, top, x, top + 4,
                                    fill=self.colours["muted"], tags="ruler")
            self.canvas.create_text(
                x, top + 11, text=human_clock(seconds), anchor="center",
                fill=self.colours["muted"], font=(_UI_FONT, 9),
                tags="ruler")
            seconds += step


def backdrop(widget, colours: dict) -> str:
    """The colour actually painted behind `widget`'s children.

    A plain Tk widget needs a real colour, but CustomTkinter's
    "transparent" means "whatever my master paints" -- so it has to be
    resolved by walking up until something names a colour.
    """
    while widget is not None:
        try:
            shade = widget.cget("fg_color")
        except Exception:
            shade = None
        if isinstance(shade, (list, tuple)):
            shade = shade[0] if ctk.get_appearance_mode() == "Light" else shade[-1]
        if shade and shade != "transparent":
            return shade
        widget = getattr(widget, "master", None)
    return colours["panel"]


def flat_label(parent, text: str, colour: str, bg: str, size: int = 11,
               family: Optional[str] = None, anchor: str = "center"):
    """A label that draws nothing of its own.

    CTkLabel keeps a canvas per label so it can round its corners, and Tk
    re-lays-out and repaints every one of them whenever anything in the
    window changes size. Ten of them per row made a forty-chapter list cost
    seven seconds to draw and half a second to open a chapter; plain Tk
    labels look identical here, where nothing is rounded or hovered.
    """
    font = (ctk.CTkFont(family=family, size=size) if family
            else ctk.CTkFont(size=size))
    return tkinter.Label(parent, text=text, fg=colour, bg=bg, font=font,
                         anchor=anchor, bd=0, highlightthickness=0,
                         padx=0, pady=0)


def glyph_button(parent, text: str, colours: dict, command: Callable,
                 width: int = 22, size: int = 11, colour: str = "muted",
                 bg: Optional[str] = None):
    """A clickable glyph.

    CTkButton draws itself on its own canvas with a rounded rectangle, which
    measured at about 65ms each -- four per row made a forty-chapter list cost
    sixteen seconds to draw. A label with a click binding is about 2ms and
    looks the same at this size.

    `width` stays in pixels, as it was when this was a CustomTkinter label,
    so callers keep their alignment; Tk counts a label's width in characters,
    so it is asked for instead as a minimum on the grid column.
    """
    resting = colours[colour]
    if bg is None:
        bg = backdrop(parent, colours)
    label = flat_label(parent, text, resting, bg, size=size)
    label._glyph_width = width
    label.bind("<Button-1>", lambda _e: command())
    label.bind("<Enter>", lambda _e: label.configure(fg=colours["text"]))
    label.bind("<Leave>", lambda _e: label.configure(fg=resting))
    try:
        label.configure(cursor=_HAND_CURSOR)
    except Exception:
        pass
    return label



#: where the fields the list updates in place sit inside a row key
KEY_TIME = 0
KEY_LABEL = 1
KEY_STATUS = 2
KEY_OPEN = 3
KEY_SELECTED = 4
KEY_TICKED = 5


def _row_key(mark, state: str = "", open_: bool = False,
             chosen: bool = False, ticked: bool = False,
             confidence: str = "", index: Optional[int] = None) -> tuple:
    """Everything a row draws, so two keys differ exactly when the row must.

    Comparing these lets the list redraw only the rows that actually changed
    instead of all of them -- which matters because a CustomTkinter row costs
    a couple of hundred milliseconds to build, and forty of them is seconds.

    `index` is which cut the row stands for. It is part of the key because
    every button on the row is bound to that number: a row that looks
    identical but has slid onto a different cut has to be rebuilt, or its
    ✕ would delete the wrong chapter.
    """
    return (round(getattr(mark, "time", 0.0), 2), mark.label,
            state or "", bool(open_), bool(chosen), bool(ticked),
            confidence or getattr(mark, "confidence", ""), index)


def human_clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


class Player:
    """Plays part of a file, and can be paused and resumed.

    afplay ships with macOS but can neither start partway into a file nor
    pause, so a snippet is cut out with ffmpeg and pausing means stopping and
    remembering where we were. Resuming cuts a fresh snippet from that point.
    The playhead position is taken from the wall clock, which is accurate
    enough to follow along by eye and costs nothing.
    """

    def __init__(self, on_state: Optional[Callable] = None):
        self.on_state = on_state
        self._proc: Optional[subprocess.Popen] = None
        self._win_stop: Optional[threading.Event] = None
        self._temp = Path(tempfile.mkdtemp(prefix="audiobook-preview-"))
        self._lock = threading.Lock()
        self._counter = 0
        # what is loaded, where it started, and where we are within it
        self.source: Optional[Path] = None
        self.origin = 0.0            # seconds into the file where play began
        self.limit: Optional[float] = None   # stop here, if given
        self._offset = 0.0           # seconds already played before this run
        self._started: Optional[float] = None

    # -- state ------------------------------------------------------------
    @property
    def playing(self) -> bool:
        with self._lock:
            if self._win_stop is not None:
                return not self._win_stop.is_set()
            return self._proc is not None and self._proc.poll() is None

    @property
    def position(self) -> float:
        """Where the playhead is, in seconds into the source file."""
        played = self._offset
        if self._started is not None and self.playing:
            played += time.monotonic() - self._started
        spot = self.origin + played
        if self.limit is not None:
            spot = min(spot, self.limit)
        return spot

    # -- control ----------------------------------------------------------
    def play(self, source: Path, start: float, seconds: float = 8.0,
             lead: float = 3.0) -> tuple:
        """Play a short window around `start` -- the quick preview."""
        return self.start_at(source, max(0.0, start - lead), seconds)

    def start_at(self, source: Path, start: float,
                 seconds: Optional[float] = None) -> tuple:
        """Play from `start`, for `seconds` (or until the end)."""
        self.stop(quiet=True)
        ffmpeg = analysis.tool("ffmpeg")
        use_winsound = sys.platform == "win32"
        afplay = None if use_winsound else analysis.tool("afplay")
        if not ffmpeg or (not use_winsound and not afplay):
            return False, "afplay or ffmpeg is unavailable"
        self._counter += 1
        snippet = self._temp / f"preview{self._counter % 4}.wav"
        cut = [ffmpeg, "-y", "-v", "error", "-ss", f"{max(0.0, start):.3f}"]
        if seconds:
            cut += ["-t", f"{seconds:.3f}"]
        cut += ["-i", str(source), "-map", "0:a:0", "-vn", "-ac", "1",
                "-ar", "22050", "-c:a", "pcm_s16le", str(snippet)]
        if subprocess.run(cut, capture_output=True,
                          **analysis._no_window_kwargs()).returncode != 0 \
                or not snippet.is_file():
            return False, "could not cut the preview"
        self.source = Path(source)
        self.origin = max(0.0, start)
        self.limit = (self.origin + seconds) if seconds else None
        self._offset = 0.0
        self._started = time.monotonic()
        if use_winsound:
            try:
                import winsound
                clip_duration = seconds or 0.0
                try:
                    with wave.open(str(snippet), "rb") as wav:
                        rate = wav.getframerate() or 22050
                        clip_duration = wav.getnframes() / float(rate)
                except Exception:
                    pass
                stop_event = threading.Event()
                with self._lock:
                    self._win_stop = stop_event
                winsound.PlaySound(
                    str(snippet),
                    winsound.SND_FILENAME | winsound.SND_ASYNC,
                )
            except Exception as exc:
                with self._lock:
                    self._win_stop = None
                self._started = None
                return False, f"audio playback failed ({exc})"
            if self.on_state:
                self.on_state(True)
            threading.Thread(
                target=self._wait_win,
                args=(stop_event, max(0.05, clip_duration)),
                daemon=True,
            ).start()
            return True, f"playing from {human_clock(self.origin)}"
        with self._lock:
            self._proc = subprocess.Popen(
                [afplay, str(snippet)], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        if self.on_state:
            self.on_state(True)
        threading.Thread(target=self._wait, daemon=True).start()
        return True, f"playing from {human_clock(self.origin)}"

    def pause(self) -> None:
        """Stop, but remember where we were so resume() carries on."""
        if not self.playing:
            return
        if self._started is not None:
            self._offset += time.monotonic() - self._started
        self._started = None
        self._kill()
        if self.on_state:
            self.on_state(False)

    def resume(self) -> tuple:
        if self.source is None:
            return False, "nothing loaded"
        spot = self.origin + self._offset
        remaining = None
        if self.limit is not None:
            remaining = max(0.5, self.limit - spot)
        return self.start_at(self.source, spot, remaining)

    def toggle(self) -> tuple:
        if self.playing:
            self.pause()
            return False, "paused"
        ok, detail = self.resume()
        return ok, detail

    def seek(self, source: Path, seconds: float,
             limit: Optional[float] = None) -> None:
        """Move the playhead without starting playback."""
        self.source = Path(source)
        self.origin = max(0.0, seconds)
        self.limit = limit
        self._offset = 0.0
        self._started = None
        self._kill()

    def _kill(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            win_stop, self._win_stop = self._win_stop, None
        if win_stop is not None:
            win_stop.set()
            try:
                import winsound
                winsound.PlaySound(None, 0)
            except Exception:
                pass
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _wait_win(self, stop_event: threading.Event, duration: float) -> None:
        stopped_early = stop_event.wait(timeout=duration)
        if stopped_early:
            return
        finished = False
        with self._lock:
            if self._win_stop is stop_event:
                stop_event.set()
                self._win_stop = None
                finished = True
        if finished:
            if self._started is not None:
                self._offset += time.monotonic() - self._started
            self._started = None
            if self.on_state:
                self.on_state(False)

    def _wait(self) -> None:
        with self._lock:
            proc = self._proc
        if proc is None:
            return
        try:
            proc.wait()
        except Exception:
            pass
        finished = False
        with self._lock:
            if self._proc is proc:
                self._proc = None
                finished = True
        if finished:
            if self._started is not None:
                self._offset += time.monotonic() - self._started
            self._started = None
            if self.on_state:
                self.on_state(False)

    def stop(self, quiet: bool = False) -> None:
        self._kill()
        self._started = None
        self._offset = 0.0
        if self.on_state and not quiet:
            self.on_state(False)

    def dispose(self) -> None:
        self.stop(quiet=True)
        try:
            for leftover in self._temp.iterdir():
                leftover.unlink()
            self._temp.rmdir()
        except Exception:
            pass


class ChapterList(ctk.CTkScrollableFrame):
    """The cuts as rows: when, what it is called, how sure we are."""

    #: how tall one chapter's row stands, gaps aside
    ROW_HEIGHT = 42

    CONFIDENCE_MARK = {"high": "●", "medium": "◐", "low": "○"}
    STATUS_MARK = {"working": "◌", "done": "✓", "failed": "✕"}

    def __init__(self, master, colours: dict, on_select: Callable,
                 on_rename: Callable, on_delete: Callable, on_preview: Callable,
                 on_toggle_expand: Optional[Callable] = None,
                 on_seek: Optional[Callable] = None,
                 on_toggle_play: Optional[Callable] = None,
                 on_split: Optional[Callable] = None,
                 on_tick: Optional[Callable] = None):
        super().__init__(master, fg_color="transparent", corner_radius=0)
        self.colours = colours
        self.on_select = on_select
        self.on_rename = on_rename
        self.on_delete = on_delete
        self.on_preview = on_preview
        self.on_toggle_expand = on_toggle_expand
        self.on_seek = on_seek
        self.on_toggle_play = on_toggle_play
        self.on_split = on_split
        self.on_tick = on_tick
        self.grid_columnconfigure(0, weight=1)
        self.rows: list = []
        self.strips: dict = {}          # global index -> ChapterStrip
        #: what is currently drawn, so the list can be added to rather than
        #: rebuilt -- rebuilding forty rows on every update made the panel
        #: flash and stall while a book was being split
        self.keys: list = []
        self.marks: dict = {}           # global index -> status glyph
        self.boxes: dict = {}           # global index -> tick glyph
        self.clocks: dict = {}          # global index -> timestamp label
        self.lengths: dict = {}         # global index -> length label
        self.entries: dict = {}         # global index -> CTkEntry for name
        #: per-slot handles so a row can be updated in place without tearing
        #: down its widgets when timestamps, titles, selection, or order change
        self._row_widgets: list = []
        #: which cut each drawn row stands for, by drawing position
        self.owners: list = []
        self._shown: dict = {}          # the arguments of the last full draw
        self._empty: Optional[ctk.CTkLabel] = None

    def show_indexed(self, visible: list, selected: Optional[int],
                     all_marks: list, total: float,
                     status: Optional[dict] = None,
                     expanded: Optional[set] = None,
                     ticked: Optional[set] = None,
                     envelope=None, pauses: Optional[list] = None,
                     position: float = 0.0, playing: bool = False) -> None:
        """Draw `visible` -- (global index, mark) pairs -- keeping the global
        index on every row, so editing a row in the one-file view still edits
        the right cut on the timeline."""
        # Update existing rows in place whenever their open/closed shape matches.
        # Destroying and rebuilding CTkFrame + CTkEntry rows every time a file
        # finishes reading or a chapter is split flashed the window, reset
        # scrolling, and stole keyboard focus from active edits.
        status = status or {}
        expanded = expanded or set()
        ticked = ticked or set()
        ordered = sorted(all_marks, key=lambda m: m.time)
        keys = self._row_keys(visible, selected, status, expanded, ticked)
        # `total` is compared as well as the keys: a chapter's length is
        # decided by where the recording ends, so adding a file at the end
        # changes the last row without changing anything it draws itself.
        if (keys == self.keys and self.rows and self._empty is None
                and self._shown.get("total") == total):
            return                        # nothing on screen needs to change

        if not visible:
            for row in self.rows:
                row.destroy()
            self.rows = []
            self.owners = []
            self._row_widgets = []
            self.strips, self.marks, self.boxes, self.lengths = {}, {}, {}, {}
            self.clocks, self.entries = {}, {}
            self.keys = []
            if self._empty is not None:
                self._empty.destroy()
            message = (
                "No custom chapter cuts yet.\n\n"
                "Build M4B Audiobook uses one chapter per file automatically, "
                "or click Find Chapters to listen for chapter breaks inside "
                "the audio.\nYou can also double-click the waveform to place "
                "a cut by hand.")
            if all_marks:
                message = ("No cuts inside this file.\n\n"
                           "There are cuts elsewhere on the timeline — switch "
                           "to All files to see them.")
            self._empty = ctk.CTkLabel(
                self, justify="left", text=message,
                font=ctk.CTkFont(size=12), text_color=self.colours["muted"])
            self._empty.grid(row=0, column=0, sticky="w", padx=12, pady=12)
            return
        if self._empty is not None:
            self._empty.destroy()
            self._empty = None

        self._shown = {"selected": selected, "total": total, "status": dict(status),
                       "expanded": set(expanded), "envelope": envelope,
                       "pauses": pauses, "position": position,
                       "playing": playing, "ticked": set(ticked)}
        ends = self._ends(visible, ordered, total)

        for slot in range(len(keys), len(self.rows)):
            self._drop_row(slot)
        del self.rows[len(keys):]
        del self.owners[len(keys):]
        del self._row_widgets[len(keys):]
        reindexed = False
        for slot, (index, mark) in enumerate(visible):
            is_open = index in expanded
            if slot < len(self.rows):
                if slot < len(self.keys) and keys[slot] == self.keys[slot]:
                    continue
                was_open = (bool(self._row_widgets[slot]["open"])
                            if slot < len(self._row_widgets) else False)
                if was_open == is_open and slot < len(self._row_widgets):
                    self._update_row_in_place(
                        slot, index, mark, ends[slot], index == selected,
                        status.get(index), is_open, envelope, pauses,
                        position, playing, index in ticked)
                    reindexed = True
                else:
                    self._drop_row(slot)
                    self.rows[slot] = self._build_row(
                        slot, index, mark, ends[slot], index == selected,
                        status.get(index), is_open, envelope, pauses,
                        position, playing, index in ticked)
                    self.owners[slot] = index
                    reindexed = True
            else:
                self.rows.append(self._build_row(
                    slot, index, mark, ends[slot], index == selected,
                    status.get(index), is_open, envelope, pauses,
                    position, playing, index in ticked))
                self.owners.append(index)
                reindexed = True
        if reindexed:
            self._reindex_widgets()
        self.keys = keys
        self._show_lengths(visible, ends)

    def _row_keys(self, visible: list, selected: Optional[int], status: dict,
                  expanded: set, ticked: set) -> list:
        """One key per visible row, in drawing order.

        The global index is part of the key: rows are now redrawn
        individually, so a row that looks the same but has moved to a
        different cut must still be rebuilt or its buttons would edit the
        wrong chapter.
        """
        return [_row_key(mark, status.get(index), index in expanded,
                         index == selected, index in ticked, index=index)
                for index, mark in visible]

    @staticmethod
    def _ends(visible: list, ordered: list, total: float) -> list:
        """Where each visible chapter stops: the next cut, or the end."""
        ends = []
        for _index, mark in visible:
            spot = ordered.index(mark)
            ends.append(ordered[spot + 1].time
                        if spot + 1 < len(ordered) else total)
        return ends

    def _show_lengths(self, visible: list, ends: list) -> None:
        """Put the right length on every row.

        A chapter's length is decided by the cut *after* it, so adding or
        moving a cut changes the row above without changing anything that
        row draws itself. Setting the text costs nothing, so all of them are
        corrected rather than trying to work out which one moved.
        """
        for slot, (index, mark) in enumerate(visible):
            label = self.lengths.get(index)
            if label is not None:
                label.configure(text=human_clock(max(0.0, ends[slot] - mark.time)))

    def _drop_row(self, slot: int) -> None:
        """Remove the row drawn at `slot` and forget the widgets it owned."""
        self.rows[slot].destroy()
        if slot < len(self.owners):
            index = self.owners[slot]
            self.strips.pop(index, None)
            self.marks.pop(index, None)
            self.boxes.pop(index, None)
            self.clocks.pop(index, None)
            self.lengths.pop(index, None)
            self.entries.pop(index, None)
        if slot < len(self._row_widgets):
            self._row_widgets[slot] = None

    def _entry_has_focus(self, entry) -> bool:
        """True when keyboard focus is currently inside `entry`."""
        try:
            focused = self.focus_get()
        except Exception:
            return False
        if focused is None:
            return False
        inner = getattr(entry, "_entry", None)
        return focused is entry or (inner is not None and focused is inner)

    def _reindex_widgets(self) -> None:
        """Rebuild the global-index lookup maps from the live row slots."""
        self.boxes = {}
        self.marks = {}
        self.clocks = {}
        self.entries = {}
        self.lengths = {}
        self.strips = {}
        for meta in self._row_widgets:
            if not meta:
                continue
            idx = meta["ref"][0]
            self.boxes[idx] = meta["box"]
            self.marks[idx] = meta["mark"]
            self.clocks[idx] = meta["clock"]
            self.entries[idx] = meta["entry"]
            self.lengths[idx] = meta["length"]
            if meta["strip"] is not None:
                self.strips[idx] = meta["strip"]

    def _apply_row_lit(self, meta: dict, lit: bool) -> None:
        """Update a row's selected/open background in place without rebuilding."""
        c = self.colours
        backing = backdrop(self, c)
        bg = c["panel2"] if lit else backing
        if meta["lit"] == lit and meta["bg"] == bg:
            return
        meta["lit"] = lit
        meta["bg"] = bg
        meta["frame"].configure(fg_color=c["panel2"] if lit else "transparent")
        for key in ("box", "chevron", "mark", "clock", "length",
                    "preview", "delete"):
            meta[key].configure(bg=bg)

    def _update_row_in_place(self, slot: int, index: int, mark, end: float,
                             chosen: bool, state: Optional[str], open_: bool,
                             envelope, pauses: Optional[list],
                             position: float, playing: bool,
                             ticked: bool) -> None:
        """Mutate an existing row's widgets in place so nothing flashes or jumps."""
        meta = self._row_widgets[slot]
        c = self.colours
        meta["ref"][0] = index
        self.owners[slot] = index
        self._apply_row_lit(meta, chosen or open_)

        if meta["ticked"] != ticked:
            meta["ticked"] = ticked
            resting = c["accent"] if ticked else c["muted"]
            box = meta["box"]
            box.configure(text="☑" if ticked else "☐", fg=resting)
            box.bind("<Leave>", lambda _e, b=box, r=resting: b.configure(fg=r))

        if state:
            glyph = self.STATUS_MARK.get(state, "○")
            colour = (c["found"] if state == "done"
                      else c["accent"] if state == "working" else c["muted"])
        else:
            glyph = self.CONFIDENCE_MARK.get(mark.confidence, "○")
            colour = c["accent"] if mark.confidence == "high" else c["muted"]
        if (meta["mark"].cget("text") != glyph
                or meta["mark"].cget("fg") != colour):
            meta["mark"].configure(text=glyph, fg=colour)

        clock_text = human_clock(mark.time)
        if meta["clock"].cget("text") != clock_text:
            meta["clock"].configure(text=clock_text)

        entry = meta["entry"]
        if not self._entry_has_focus(entry):
            try:
                if entry.get() != mark.label:
                    entry.delete(0, "end")
                    entry.insert(0, mark.label)
            except Exception:
                pass

        length_text = human_clock(max(0.0, end - mark.time))
        if meta["length"].cget("text") != length_text:
            meta["length"].configure(text=length_text)

        if open_ and meta["strip"] is not None:
            meta["strip"].show(envelope, pauses or [], mark.time,
                               max(0.5, end - mark.time), position, playing)

    def set_selected(self, selected: Optional[int]) -> None:
        """Highlight the selected chapter in place without rebuilding rows.

        Clicking into a chapter's name box triggers <FocusIn> -> selection;
        rebuilding the row there destroyed the entry the user just clicked.
        """
        previous = self._shown.get("selected")
        if previous == selected:
            return
        self._shown["selected"] = selected
        expanded = self._shown.get("expanded") or set()
        for slot, meta in enumerate(self._row_widgets):
            if not meta:
                continue
            idx = meta["ref"][0]
            if idx != previous and idx != selected:
                continue
            chosen = idx == selected
            self._apply_row_lit(meta, chosen or (idx in expanded))
            if slot < len(self.keys):
                key = list(self.keys[slot])
                key[KEY_SELECTED] = chosen
                self.keys[slot] = tuple(key)

    def update_status(self, index: int, state: Optional[str],
                      confidence: str = "low") -> bool:
        """Change one row's mark in place. True if the row was there to change.

        Used while splitting: the row already exists and only its ✓ needs to
        move, so nothing is destroyed and nothing flashes.
        """
        label = self.marks.get(index)
        if label is None:
            return False
        c = self.colours
        if state:
            glyph = self.STATUS_MARK.get(state, "○")
            colour = (c["found"] if state == "done"
                      else c["accent"] if state == "working" else c["muted"])
        else:
            glyph = self.CONFIDENCE_MARK.get(confidence, "○")
            colour = c["accent"] if confidence == "high" else c["muted"]
        label.configure(text=glyph, fg=colour)
        # keep the remembered state honest, or the next diff would rebuild
        # this row to make a change that has already been made
        self._remember(index, "status", state)
        return True

    def set_ticked(self, index: int, ticked: bool) -> bool:
        """Repaint one tick box. True if the row was there to repaint."""
        box = self.boxes.get(index)
        if box is None:
            return False
        resting = self.colours["accent"] if ticked else self.colours["muted"]
        box.configure(text="☑" if ticked else "☐", fg=resting)
        box.bind("<Leave>", lambda _e, b=box, r=resting: b.configure(fg=r))
        self._remember(index, "ticked", ticked)
        return True

    def _remember(self, index: int, what: str, value) -> None:
        """Record a change made in place, in both the state and the keys.

        Without this the next diff still holds the old value and rebuilds a
        row that is already correct -- which is exactly the flash these
        in-place updates avoid.
        """
        if what == "status":
            status = dict(self._shown.get("status") or {})
            if value:
                status[index] = value
            else:
                status.pop(index, None)
            self._shown["status"] = status
        else:
            chosen = set(self._shown.get("ticked") or set())
            chosen.add(index) if value else chosen.discard(index)
            self._shown["ticked"] = chosen
        field = KEY_STATUS if what == "status" else KEY_TICKED
        settled = (value or "") if what == "status" else bool(value)
        for slot, owner in enumerate(self.owners):
            if owner == index and slot < len(self.keys):
                key = list(self.keys[slot])
                key[field] = settled
                self.keys[slot] = tuple(key)
            if (what == "ticked" and owner == index
                    and slot < len(self._row_widgets) and self._row_widgets[slot]):
                self._row_widgets[slot]["ticked"] = bool(value)

    def update_labels_in_place(self, indices, all_marks: list) -> None:
        """Update other rows' name entries without rebuilding or stealing focus."""
        for idx in indices:
            if not (0 <= idx < len(all_marks)):
                continue
            label = all_marks[idx].label
            entry = self.entries.get(idx)
            if entry is not None and not self._entry_has_focus(entry):
                try:
                    if entry.get() != label:
                        entry.delete(0, "end")
                        entry.insert(0, label)
                except Exception:
                    pass
            for slot, owner in enumerate(self.owners):
                if owner == idx and slot < len(self.keys):
                    key = list(self.keys[slot])
                    key[KEY_LABEL] = label
                    self.keys[slot] = tuple(key)

    def can_append(self, visible: list) -> bool:
        """True when the list has only grown at the end since the last draw."""
        if not self.keys or self._empty is not None:
            return False
        state = self._shown
        keys = self._row_keys(visible, state.get("selected"),
                              state.get("status") or {},
                              state.get("expanded") or set(),
                              state.get("ticked") or set())
        return len(keys) > len(self.keys) and keys[:len(self.keys)] == self.keys

    def append_indexed(self, visible: list, all_marks: list,
                       total: float) -> None:
        """Draw only the rows that are new, leaving the rest untouched."""
        state = self._shown
        start = len(self.keys)
        expanded_state = state.get("expanded") or set()
        ticked_state = state.get("ticked") or set()
        ordered = sorted(all_marks, key=lambda m: m.time)
        ends = self._ends(visible, ordered, total)
        for slot, (index, mark) in enumerate(visible[start:], start):
            self.rows.append(self._build_row(
                slot, index, mark, ends[slot],
                index == state.get("selected"),
                (state.get("status") or {}).get(index),
                index in expanded_state,
                state.get("envelope"), state.get("pauses"),
                state.get("position", 0.0), state.get("playing", False),
                index in ticked_state))
            self.owners.append(index)
        self.keys = self._row_keys(visible, state.get("selected"),
                                   state.get("status") or {},
                                   expanded_state, ticked_state)
        self._shown["total"] = total
        # the row that used to be last now ends at the new cut, not at the
        # end of the book
        self._show_lengths(visible, ends)

    def _build_row(self, row_number: int, index: int, mark,
                   end: float, chosen: bool, state: Optional[str] = None,
                   open_: bool = False, envelope=None,
                   pauses: Optional[list] = None, position: float = 0.0,
                   playing: bool = False, ticked: bool = False):
        c = self.colours
        backing = backdrop(self, c)
        # Mutable slot index so callbacks follow the row if an in-place update
        # shifts cuts above it without destroying and rebuilding this widget.
        ref = [index]
        # The holder paints nothing, so it is a plain frame: a CTkFrame keeps
        # a canvas even when it is transparent, and Tk repaints every one of
        # them whenever the window relays itself out.
        holder = tkinter.Frame(self, bg=backing, bd=0, highlightthickness=0)
        holder.grid(row=row_number, column=0, sticky="ew", pady=2)
        holder.grid_columnconfigure(0, weight=1)
        lit = chosen or open_
        # the one thing on the row that really does draw itself: the rounded
        # highlight behind a chapter that is selected or open
        row = ctk.CTkFrame(holder,
                           fg_color=c["panel2"] if lit else "transparent",
                           corner_radius=8)
        row.grid(row=0, column=0, sticky="ew")
        row.grid_columnconfigure(4, weight=1)
        # Plain labels are tighter than the CustomTkinter ones they replaced,
        # so the row is told how tall it used to be rather than letting the
        # whole list quietly compact.
        row.grid_rowconfigure(0, minsize=self.ROW_HEIGHT)
        bg = c["panel2"] if lit else backing
        for column, least in ((0, 28), (1, 22), (2, 22), (3, 62),
                              (5, 58), (6, 26), (7, 34)):
            row.grid_columnconfigure(column, minsize=least)
        # a tick box, so two chapters the finder wrongly split apart can be
        # selected and put back together
        box = glyph_button(
            row, "☑" if ticked else "☐", c,
            lambda r=ref: (self.on_tick or (lambda _i: None))(r[0]),
            width=20, size=13, bg=bg,
            colour="accent" if ticked else "muted")
        box.grid(row=0, column=0, padx=(8, 0))
        self.boxes[index] = box
        # a chevron that opens the chapter without playing anything
        chevron = glyph_button(
            row, "▼" if open_ else "►", c,
            lambda r=ref: (self.on_toggle_expand or (lambda _i: None))(r[0]),
            width=20, size=10, bg=bg)
        chevron.grid(row=0, column=1, padx=(2, 0))

        # while splitting, the row shows what is happening to it instead of
        # how confident the detection was -- that question is settled by then
        if state:
            glyph = self.STATUS_MARK.get(state, "○")
            colour = (c["found"] if state == "done"
                      else c["accent"] if state == "working" else c["muted"])
        else:
            glyph = self.CONFIDENCE_MARK.get(mark.confidence, "○")
            colour = c["accent"] if mark.confidence == "high" else c["muted"]
        mark_label = flat_label(row, glyph, colour, bg, size=13)
        mark_label.grid(row=0, column=2, padx=(4, 2), pady=7)
        self.marks[index] = mark_label
        clock_label = flat_label(row, human_clock(mark.time), c["text"], bg,
                                 family=_MONO_FONT, anchor="w")
        clock_label.grid(row=0, column=3, sticky="w")
        self.clocks[index] = clock_label

        name = ctk.CTkEntry(row, height=26, corner_radius=6,
                            font=ctk.CTkFont(size=12))
        name.insert(0, mark.label)
        name.grid(row=0, column=4, sticky="ew", padx=8)
        name.bind("<KeyRelease>",
                  lambda _e, r=ref, w=name: self.on_rename(r[0], w.get()))
        name.bind("<FocusIn>", lambda _e, r=ref: self.on_select(r[0]))
        self.entries[index] = name

        length = max(0.0, end - mark.time)
        length_label = flat_label(row, human_clock(length), c["muted"], bg,
                                  anchor="e")
        length_label.grid(row=0, column=5, padx=(0, 6), sticky="e")
        self.lengths[index] = length_label
        preview_btn = glyph_button(
            row, "▶", c, lambda r=ref: self.on_preview(r[0]),
            width=26, size=12, bg=bg)
        preview_btn.grid(row=0, column=6)
        delete_btn = glyph_button(
            row, "✕", c, lambda r=ref: self.on_delete(r[0]),
            width=26, size=12, bg=bg)
        delete_btn.grid(row=0, column=7, padx=(0, 8))

        strip = None
        if open_:
            strip = ChapterStrip(
                holder, c,
                on_seek=lambda spot, r=ref: (self.on_seek or
                                             (lambda *_a: None))(r[0], spot),
                on_toggle_play=lambda r=ref: (self.on_toggle_play or
                                              (lambda _i: None))(r[0]),
                on_split=lambda spot, r=ref: (self.on_split or
                                              (lambda *_a: None))(r[0], spot))
            strip.grid(row=1, column=0, sticky="ew")
            strip.show(envelope, pauses or [], mark.time,
                       max(0.5, end - mark.time), position, playing)
            self.strips[index] = strip
        meta = {
            "ref": ref, "holder": holder, "frame": row, "box": box,
            "chevron": chevron, "mark": mark_label, "clock": clock_label,
            "entry": name, "length": length_label, "preview": preview_btn,
            "delete": delete_btn, "lit": lit, "open": open_, "strip": strip,
            "ticked": ticked, "bg": bg,
        }
        while len(self._row_widgets) <= row_number:
            self._row_widgets.append(None)
        self._row_widgets[row_number] = meta
        return holder


class ChapterStrip(ctk.CTkFrame):
    """One chapter's own waveform, with a transport under it.

    Expanding a chapter does not start playback: the point is to be able to
    look at it, scrub around and find a boundary the detector missed, then
    split there. Arrow keys nudge the playhead for the last second of
    precision, which is hard to hit with a mouse on a thirty minute chapter.
    """

    HEIGHT = 56
    NUDGE = 1.0          # seconds per arrow press
    FINE = 0.1           # ...with shift held

    def __init__(self, master, colours: dict, on_seek: Callable,
                 on_toggle_play: Callable, on_split: Callable):
        super().__init__(master, fg_color="transparent")
        self.colours = colours
        self.on_seek = on_seek
        self.on_toggle_play = on_toggle_play
        self.on_split = on_split
        self.start = 0.0
        self.duration = 1.0
        self.position = 0.0
        self._envelope = None
        self._pauses: list = []
        self._photo = None
        self._key = None
        self._width = 1
        self.grid_columnconfigure(0, weight=1)

        self.canvas = tkinter.Canvas(self, height=self.HEIGHT,
                                     highlightthickness=0, bd=0,
                                     bg=colours["panel2"], takefocus=True)
        self.canvas.grid(row=0, column=0, sticky="ew", padx=(46, 10))
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_press)
        self.canvas.bind("<Left>", lambda e: self._nudge(-1, e))
        self.canvas.bind("<Right>", lambda e: self._nudge(1, e))
        self.canvas.bind("<space>", lambda _e: self.on_toggle_play())

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", padx=(46, 10), pady=(4, 8))
        bar.grid_columnconfigure(2, weight=1)
        self.play_button = ctk.CTkButton(
            bar, text="▶  Play", width=78, height=26, corner_radius=6,
            fg_color=colours["panel2"], hover_color=colours["panel"],
            text_color=colours["text"], font=ctk.CTkFont(size=11),
            command=self.on_toggle_play)
        self.play_button.grid(row=0, column=0)
        self.clock = ctk.CTkLabel(bar, text="0:00", width=104, anchor="w",
                                  font=ctk.CTkFont(family=_MONO_FONT, size=11),
                                  text_color=colours["muted"])
        self.clock.grid(row=0, column=1, padx=(8, 0))
        ctk.CTkLabel(bar, text="click or drag to scrub  ·  ← → to nudge, "
                              "shift for fine  ·  space to play",
                     font=ctk.CTkFont(size=10), text_color=colours["muted"]
                     ).grid(row=0, column=2, sticky="w")
        self.split_button = ctk.CTkButton(
            bar, text="Split here", width=84, height=26, corner_radius=6,
            fg_color=colours["accent"], hover_color=colours["accent_hover"],
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self.on_split(self.position))
        self.split_button.grid(row=0, column=3, padx=(8, 0))

    # -- geometry ---------------------------------------------------------
    def _x_for(self, seconds: float) -> float:
        return (seconds - self.start) / max(0.001, self.duration) * max(1, self._width)

    def _time_for(self, x: float) -> float:
        share = x / max(1, self._width)
        return max(self.start,
                   min(self.start + self.duration,
                       self.start + share * self.duration))

    # -- events -----------------------------------------------------------
    def _on_resize(self, event) -> None:
        if abs(event.width - self._width) > 2:
            self._width = max(1, event.width)
            self.redraw(wave_dirty=True)

    def _on_press(self, event) -> None:
        self.canvas.focus_set()
        self.on_seek(self._time_for(event.x))

    def _nudge(self, direction: int, event) -> None:
        step = self.FINE if (event.state & 0x0001) else self.NUDGE
        self.on_seek(max(self.start,
                         min(self.start + self.duration,
                             self.position + direction * step)))
        return "break"

    # -- drawing ----------------------------------------------------------
    def show(self, envelope, pauses: list, start: float, duration: float,
             position: float, playing: bool) -> None:
        self._envelope = envelope
        self._pauses = pauses or []
        self.start = start
        self.duration = max(0.001, duration)
        self.position = position
        self.play_button.configure(text="⏸  Pause" if playing else "▶  Play")
        into = max(0.0, position - start)
        self.clock.configure(
            text=f"{human_clock(into)} / {human_clock(self.duration)}")
        self.redraw()

    def redraw(self, wave_dirty: bool = False) -> None:
        width = max(1, self._width)
        key = (id(self._envelope), round(self.start, 2),
               round(self.duration, 2), width)
        if wave_dirty or key != self._key or self._photo is None:
            image = render_wave(width, self.HEIGHT, self.colours,
                                self._envelope, self.start, self.duration,
                                self._pauses)
            self._photo = ImageTk.PhotoImage(image, master=self.canvas)
            self._key = key
            self.canvas.delete("wave")
            self.canvas.create_image(0, 0, anchor="nw", image=self._photo,
                                     tags="wave")
            self.canvas.tag_lower("wave")
        self.canvas.delete("head")
        x = self._x_for(self.position)
        self.canvas.create_line(x, 0, x, self.HEIGHT, width=2,
                                fill=self.colours["found"], tags="head")
        self.canvas.create_polygon(x - 4, 0, x + 4, 0, x, 7, tags="head",
                                   fill=self.colours["found"],
                                   outline=self.colours["found"])


class WordsPicker(ctk.CTkFrame):
    """A compact count that opens into a place to add chapter words.

    Forty-odd words is far too many to list in a sidebar all the time, and
    almost never the thing being looked at -- so it reads "44 words" until you
    want it, and then opens as an overlay in the window. A separate Toplevel
    would sit behind the main window on macOS.
    """

    def __init__(self, master, colours: dict, on_change: Callable,
                 in_use: Callable, extras: Callable, on_remove: Callable):
        super().__init__(master, fg_color=colours["panel2"], corner_radius=8,
                         border_width=1, border_color=colours["border"])
        self.colours = colours
        self.on_change = on_change         # (words) -> add these
        self.on_remove = on_remove         # (word) -> take this one out
        self.in_use = in_use               # () -> every word being listened for
        self.extras = extras               # () -> the ones added by hand
        self.popup: Optional[ctk.CTkFrame] = None
        self._dismiss_binding = None
        self._escape_binding = None

        self.label = ctk.CTkLabel(self, text="", anchor="w",
                                  font=ctk.CTkFont(size=11),
                                  text_color=colours["muted"])
        self.label.grid(row=0, column=0, padx=(9, 5), pady=4)
        self.chevron = ctk.CTkLabel(self, text="▼", width=12,
                                    font=ctk.CTkFont(size=10, weight="bold"),
                                    text_color=colours["muted"])
        self.chevron.grid(row=0, column=1, padx=(0, 8))
        self.refresh()

    def refresh(self) -> None:
        total = len(self.in_use())
        added = len(self.extras())
        text = f"Looking for {total} word{'s' if total != 1 else ''}"
        if added:
            text += f"  (+{added} yours)"
        self.label.configure(text=text)
        if self.popup is not None:
            self._fill(self._body)

    # -- opening and closing ---------------------------------------------
    def toggle(self) -> None:
        self.close() if self.popup is not None else self.open()

    def close(self) -> None:
        root = self.winfo_toplevel()
        for attribute, sequence in (("_dismiss_binding", "<Button-1>"),
                                    ("_escape_binding", "<Escape>")):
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

    def _dismiss_if_outside(self, event) -> None:
        if self.popup is None:
            return
        target = str(getattr(event, "widget", ""))
        if not (target.startswith(str(self.popup))
                or target.startswith(str(self))):
            self.close()

    def open(self) -> None:
        self.close()
        c = self.colours
        root = self.winfo_toplevel()
        panel = self.popup = ctk.CTkFrame(root, fg_color=c["panel2"],
                                          corner_radius=8, border_width=1,
                                          border_color=c["border"])
        panel.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(panel, text="WORDS THAT START A CHAPTER", anchor="w",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=c["muted"]).grid(row=0, column=0, sticky="w",
                                                 padx=12, pady=(10, 6))
        entry_row = ctk.CTkFrame(panel, fg_color="transparent")
        entry_row.grid(row=1, column=0, sticky="ew", padx=12)
        entry_row.grid_columnconfigure(0, weight=1)
        self.entry = ctk.CTkEntry(entry_row, height=28, corner_radius=7,
                                  width=190, font=ctk.CTkFont(size=12),
                                  placeholder_text="add a word — e.g. stave")
        self.entry.grid(row=0, column=0, sticky="ew")
        self.entry.bind("<Return>", lambda _e: self._add())
        ctk.CTkButton(entry_row, text="Add", width=52, height=28,
                      corner_radius=7, fg_color=c["accent"],
                      hover_color=c["accent_hover"],
                      font=ctk.CTkFont(size=11, weight="bold"),
                      command=self._add).grid(row=0, column=1, padx=(6, 0))

        self._body = ctk.CTkScrollableFrame(
            panel, fg_color="transparent", corner_radius=0, width=250,
            height=190, scrollbar_button_color=c["panel"],
            scrollbar_button_hover_color=c["accent"])
        self._body.grid(row=2, column=0, sticky="nsew", padx=8, pady=(8, 10))
        self._body.grid_columnconfigure(0, weight=1)
        self._fill(self._body)

        root.update_idletasks()
        width = panel.winfo_reqwidth()
        left = self.winfo_rootx() - root.winfo_rootx()
        y = self.winfo_rooty() - root.winfo_rooty() + self.winfo_height() + 6
        x = max(8, min(left + self.winfo_width() - width,
                       root.winfo_width() - width - 8))
        panel.place(x=x, y=y)
        panel.lift()
        self.entry.focus_set()
        self._dismiss_binding = root.bind("<Button-1>",
                                          self._dismiss_if_outside, add="+")
        self._escape_binding = root.bind("<Escape>", lambda _e: self.close(),
                                         add="+")

    # -- contents ----------------------------------------------------------
    def _fill(self, body) -> None:
        """Every word in use, stacked, each one removable.

        A built-in word is no more sacred than an added one -- a word that
        never appears in your books is only a chance to be wrong -- so they all
        get the same ✕.
        """
        for child in body.winfo_children():
            child.destroy()
        c = self.colours
        in_use = self.in_use()
        yours = set(self.extras())
        for row, word in enumerate(in_use):
            line = ctk.CTkFrame(body, fg_color=c["panel"], corner_radius=6)
            line.grid(row=row, column=0, sticky="ew", pady=1)
            line.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(line, text=word.title(), anchor="w",
                         font=ctk.CTkFont(size=12), text_color=c["text"]
                         ).grid(row=0, column=0, sticky="w", padx=(10, 4),
                                pady=5)
            if word in yours:
                ctk.CTkLabel(line, text="yours", anchor="e",
                             font=ctk.CTkFont(size=9),
                             text_color=c["muted"]).grid(row=0, column=1,
                                                         padx=(0, 4))
            ctk.CTkButton(line, text="✕", width=26, height=22, corner_radius=5,
                          fg_color="transparent", hover_color=c["panel2"],
                          text_color=c["muted"], font=ctk.CTkFont(size=11),
                          command=lambda w=word: self._remove(w)
                          ).grid(row=0, column=2, padx=(0, 6))
        if not in_use:
            ctk.CTkLabel(body, justify="left", wraplength=228,
                         text="No words left. Chapters can still be found from "
                              "bare numbers and from Prologue, Epilogue and "
                              "the like — add a word above to listen for it.",
                         font=ctk.CTkFont(size=11), text_color=c["muted"]
                         ).grid(row=0, column=0, sticky="w", pady=6)

    def _add(self) -> None:
        word = self.entry.get().strip()
        if not word:
            return
        self.entry.delete(0, "end")
        self.on_change(list(self.extras()) + [word])

    def _remove(self, word: str) -> None:
        self.on_remove(word)
