#!/usr/bin/env python3
"""Finding chapter boundaries inside audio files, and levelling them.

The hard part is knowing where a chapter actually starts. Two things were
measured on a real audiobook before any of this was written:

  * Silence alone is not enough. In Oathbringer the gaps between chapters are
    only 0.6-0.9s -- no longer than the gaps between paragraphs -- so on half
    the boundaries tested the longest nearby pause was 10 seconds away from the
    real mark. Pauses make good candidates and terrible answers.
  * Narrators do not say "Chapter". That book announces chapters as
    "1. Broken and Divided", a bare number and a title. Matching only
    /chapter \\d+/ would have found nothing at all.

So: transcribe, look for an announcement shaped like a chapter opening that
sits just after a pause, then require the numbers to form a rising sequence
across the file. A stray "seventeen soldiers" in the middle of a paragraph
cannot survive that last test, which is what makes the detection trustworthy.
"""
from __future__ import annotations

import array
import json
import math
import operator
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

# --- tunables -------------------------------------------------------------
# 2 kHz (1 kHz Nyquist) captures speech fundamentals and pause energy while
# cutting ffmpeg PCM volume and Python work by 4x compared to 8 kHz.
ENVELOPE_RATE = 2000       # Hz; plenty to see loudness, cheap to decode
ENVELOPE_HOP = 0.05        # seconds per envelope bucket
PAUSE_FLOOR_MARGIN = 6.0   # dB above the measured noise floor counts as quiet
MIN_PAUSE = 0.35           # seconds; shorter than this is just a breath
#: how far back from an announcement we will look for a pause to cut in
SNAP_WINDOW = 6.0
#: a part title page this close before a chapter belongs to that chapter
PART_PAGE_WINDOW = 45.0

#: Where a named division can plausibly sit, as a fraction of the recording.
#: A book's preface is not 40 minutes into chapter five -- there, the word is
#: part of an epigraph's attribution, not a heading. Anything absent from this
#: table may appear anywhere.
NAMED_POSITION = {
    "prolog": (0.0, 0.15), "prologue": (0.0, 0.15),
    "preface": (0.0, 0.15), "foreword": (0.0, 0.15),
    "forward": (0.0, 0.15), "introduction": (0.0, 0.15),
    "dedication": (0.0, 0.15),
    "epilog": (0.70, 1.0), "epilogue": (0.70, 1.0),
    "afterword": (0.70, 1.0), "afterward": (0.70, 1.0),
    "acknowledgements": (0.70, 1.0), "acknowledgments": (0.70, 1.0),
    "acknowledgement": (0.70, 1.0), "acknowledgment": (0.70, 1.0),
    "appendix": (0.70, 1.0), "endnote": (0.70, 1.0), "endnotes": (0.70, 1.0),
}
#: loudness target for audiobooks; Audible's own spec sits in this region
TARGET_LUFS = -18.0
TARGET_PEAK = -3.0


def _no_window_kwargs() -> dict:
    """Stop Windows from flashing a console window whenever a CLI tool runs."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _run(cmd: list, **kw) -> subprocess.CompletedProcess:
    if sys.platform == "win32" and "creationflags" not in kw:
        kw = {**kw, **_no_window_kwargs()}
    return subprocess.run([str(c) for c in cmd], capture_output=True, **kw)


def tool(name: str) -> Optional[str]:
    """Absolute path to a command line tool, or None.

    PATH is asked first because the app puts the copies inside its own bundle
    at the front of it -- on a machine without Homebrew or system installs
    those are the only ones there are.
    """
    found = shutil.which(name)
    if found:
        return found
    if sys.platform == "win32":
        candidates = []
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            candidates.append(exe_dir / "tools" / "bin")
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                candidates.append(Path(meipass) / "tools" / "bin")
        names = (name, f"{name}.exe") if not name.lower().endswith(".exe") else (name,)
        for folder in candidates:
            for item in names:
                candidate = folder / item
                if candidate.is_file():
                    return str(candidate)
        return None
    for folder in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        candidate = Path(folder) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


# ---------------------------------------------------------------------------
# Loudness envelope
# ---------------------------------------------------------------------------

@dataclass
class Envelope:
    """A loudness reading every `hop` seconds, in dBFS."""
    values: list
    hop: float
    _pct_cache: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def duration(self) -> float:
        return len(self.values) * self.hop

    def at(self, seconds: float) -> float:
        if not self.values:
            return -120.0
        index = min(len(self.values) - 1, max(0, int(seconds / self.hop)))
        return self.values[index]

    def percentile(self, fraction: float) -> float:
        if not self.values:
            return -120.0
        key = (len(self.values), fraction)
        cached = self._pct_cache.get(key)
        if cached is not None:
            return cached
        # Sorting a million-sample book twice per waveform draw stalled the UI
        # thread; stride down huge envelopes and cache the result per length.
        step = max(1, len(self.values) // 25_000) if len(self.values) > 50_000 else 1
        ordered = sorted(self.values[::step] if step > 1 else self.values)
        spot = min(len(ordered) - 1, max(0, int(len(ordered) * fraction)))
        value = ordered[spot]
        self._pct_cache[key] = value
        return value

    @property
    def noise_floor(self) -> float:
        return self.percentile(0.05)

    @property
    def speech_level(self) -> float:
        return self.percentile(0.75)


def read_envelope(path: Path, hop: float = ENVELOPE_HOP,
                  start: float = 0.0, duration: Optional[float] = None,
                  ffmpeg: Optional[str] = None) -> Envelope:
    """Decode to mono PCM and reduce it to one RMS reading per `hop`.

    Streams ffmpeg's stdout in fixed chunks rather than buffering the entire
    recording in RAM (a 14-hour book at 8 kHz used to buffer ~800 MB of raw
    PCM) and sums squares in C via `map(operator.mul, ...)` so multi-hour
    waveforms load ~9x faster.
    """
    ffmpeg = ffmpeg or tool("ffmpeg")
    if not ffmpeg:
        return Envelope([], hop)
    cmd = [ffmpeg, "-v", "quiet"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-i", str(path), "-ac", "1", "-ar", str(ENVELOPE_RATE),
            "-f", "s16le", "-"]
    per_bucket = max(1, int(ENVELOPE_RATE * hop))
    bucket_bytes = per_bucket * 2
    # Read ~512 buckets per chunk (~100 KB at 2 kHz / 50 ms hop) so memory stays
    # tiny regardless of audiobook length.
    chunk_bytes = bucket_bytes * 512
    mul = operator.mul
    sqrt = math.sqrt
    log10 = math.log10
    values: list[float] = []
    carry = b""
    proc = subprocess.Popen(
        [str(c) for c in cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        **_no_window_kwargs(),
    )
    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(chunk_bytes)
            if not raw:
                break
            if carry:
                raw = carry + raw
            usable = (len(raw) // bucket_bytes) * bucket_bytes
            carry = raw[usable:]
            if not usable:
                continue
            samples = array.array("h")
            samples.frombytes(raw[:usable])
            view = memoryview(samples)
            for i in range(0, len(samples), per_bucket):
                window = view[i:i + per_bucket]
                total = sum(map(mul, window, window))
                if total > 0:
                    rms = sqrt(total / per_bucket)
                    values.append(20.0 * log10(rms / 32768.0))
                else:
                    values.append(-120.0)
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return Envelope(values, hop)


# ---------------------------------------------------------------------------
# Pauses
# ---------------------------------------------------------------------------

@dataclass
class Pause:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def middle(self) -> float:
        return (self.start + self.end) / 2.0


def find_pauses(envelope: Envelope, min_duration: float = MIN_PAUSE,
                margin: float = PAUSE_FLOOR_MARGIN) -> list:
    """Stretches quiet enough to cut in.

    The threshold is measured from the recording rather than fixed: the file
    that prompted this feature peaks at -12.8dB with a -60dB floor, so any
    absolute figure is wrong for something.
    """
    if not envelope.values:
        return []
    threshold = envelope.noise_floor + margin
    # never treat ordinary speech as silence, however quiet the recording
    threshold = min(threshold, envelope.speech_level - 12.0)
    pauses, run_start = [], None
    for index, value in enumerate(envelope.values):
        quiet = value < threshold
        if quiet and run_start is None:
            run_start = index
        elif not quiet and run_start is not None:
            pause = Pause(run_start * envelope.hop, index * envelope.hop)
            if pause.duration >= min_duration:
                pauses.append(pause)
            run_start = None
    if run_start is not None:
        pause = Pause(run_start * envelope.hop, envelope.duration)
        if pause.duration >= min_duration:
            pauses.append(pause)
    return pauses


# ---------------------------------------------------------------------------
# Reading spoken numbers
# ---------------------------------------------------------------------------

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11,
    "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15,
    "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "twentieth": 20, "thirtieth": 30, "fortieth": 40, "fiftieth": 50,
    "sixtieth": 60, "seventieth": 70, "eightieth": 80, "ninetieth": 90,
}


_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500,
                 "m": 1000}
_ROMAN_SHAPE = re.compile(r"^m{0,3}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})"
                          r"(ix|iv|v?i{0,3})$", re.I)


def roman_number(text: str, allow_single: bool = False) -> Optional[int]:
    """"IV" -> 4. Classics and poetry number their divisions this way.

    A lone "I" is only read as a number when a division word introduced it --
    "Chapter I" is a heading, "I went home" is not.
    """
    word = text.strip().rstrip(".").lower()
    if not word or not _ROMAN_SHAPE.match(word):
        return None
    if len(word) < 2 and not allow_single:
        return None
    total, previous = 0, 0
    for letter in reversed(word):
        value = _ROMAN_VALUES[letter]
        total += -value if value < previous else value
        previous = max(previous, value)
    return total or None


def spoken_number(text: str, allow_single_roman: bool = False) -> Optional[int]:
    """"twenty-three" -> 23, "IV" -> 4. None when it is not a number."""
    words = re.split(r"[\s-]+", text.strip().lower())
    words = [w.strip(".,:;!?") for w in words if w.strip(".,:;!?")]
    if not words:
        return None
    if len(words) == 1 and words[0].isdigit():
        return int(words[0])
    if len(words) == 1:
        as_roman = roman_number(words[0], allow_single_roman)
        if as_roman is not None:
            return as_roman
    total, seen = 0, False
    for word in words:
        if word in _TENS:
            total += _TENS[word]; seen = True
        elif word in _UNITS:
            total += _UNITS[word]; seen = True
        elif word == "hundred" and seen:
            total = (total or 1) * 100
        elif word == "and" and seen:
            continue
        else:
            return None
    return total if seen else None


#: Words that introduce a numbered division, in two tiers.
#:
#: A "strong" word is one that means a division and little else, so hearing it
#: after a pause is enough on its own -- which matters for a book that
#: restarts its numbering inside each part.
STRONG_DIVISIONS = ("chapter", "part", "book", "volume", "canto")
#: A "weak" word is one that appears in ordinary narration just as readily --
#: "act three of the play", "track one" -- so it has to earn its place by
#: fitting the book's rising sequence, exactly as a bare number does.
WEAK_DIVISIONS = ("section", "act", "scene", "episode", "track", "session",
                  "entry", "case", "phase", "unit", "module", "verse",
                  "canticle")

#: Extra words the person using the app has added for their own book. No list
#: covers every convention, so this is editable rather than guessed at.
EXTRA_DIVISIONS: tuple = ()
#: ...and words they have taken out, built-in ones included. A word that never
#: appears in their books is only a chance to be wrong.
REMOVED_DIVISIONS: tuple = ()


def _tidy_words(words: Iterable[str]) -> tuple:
    cleaned = []
    for word in words:
        text = re.sub(r"[^A-Za-z' -]", "", str(word)).strip().lower()
        if text and text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned)


def set_removed_divisions(words: Iterable[str]) -> tuple:
    """Take words out of the list, whether built in or added."""
    global REMOVED_DIVISIONS
    REMOVED_DIVISIONS = _tidy_words(words)
    _rebuild_patterns()
    return REMOVED_DIVISIONS


def set_extra_divisions(words: Iterable[str]) -> tuple:
    """Teach the finder words this book uses for its chapters.

    Adding a word that had been removed puts it back, which is what someone
    typing it in plainly means.
    """
    global EXTRA_DIVISIONS, REMOVED_DIVISIONS
    EXTRA_DIVISIONS = _tidy_words(words)
    REMOVED_DIVISIONS = tuple(w for w in REMOVED_DIVISIONS
                              if w not in EXTRA_DIVISIONS)
    _rebuild_patterns()
    return EXTRA_DIVISIONS


def division_words() -> tuple:
    """Every word in use, longest first.

    Longest first so "book the first" cannot be shadowed by "book".
    """
    words = set(EXTRA_DIVISIONS) | set(STRONG_DIVISIONS) | set(WEAK_DIVISIONS)
    words -= set(REMOVED_DIVISIONS)
    return tuple(sorted(words, key=lambda w: (-len(w), w)))


def division_words_in_use() -> tuple:
    """Every word currently being listened for, alphabetically."""
    return tuple(sorted(division_words()))


def is_strong_division(kind: str) -> bool:
    """A word trusted on its own, rather than needing the sequence test."""
    lowered = (kind or "").strip().lower()
    if lowered in REMOVED_DIVISIONS:
        return False
    return lowered in STRONG_DIVISIONS or lowered in EXTRA_DIVISIONS


#: An announcement is a number or a named division, optionally with a title.
#: Named divisions, as regexes -- a transcriber is not a copy editor. Whisper
#: wrote "Prolog" for the prologue of the very file this was tested on, so the
#: -ue endings have to be optional or that chapter is simply lost.
_NAMED_PATTERNS = (
    r"prolog(?:ue)?", r"epilog(?:ue)?", r"for(?:e)?w(?:o|a)rd", r"preface",
    r"introduction", r"afterw(?:o|a)rd", r"interludes?", r"postscript",
    r"appendix", r"acknowledge?ments?", r"dedication", r"endnotes?",
    r"coda", r"prelude", r"author'?s note",
)
#: canonical spelling for display, keyed by what the regex matched
_NAMED_CANONICAL = {
    "prolog": "Prologue", "prologue": "Prologue",
    "epilog": "Epilogue", "epilogue": "Epilogue",
    "foreword": "Foreword", "forward": "Foreword",
    "afterword": "Afterword", "afterward": "Afterword",
    "acknowledgment": "Acknowledgements", "acknowledgments": "Acknowledgements",
    "acknowledgement": "Acknowledgements", "acknowledgements": "Acknowledgements",
    "forword": "Foreword", "forward": "Foreword", "foreward": "Foreword",
    "author's note": "Author's Note", "authors note": "Author's Note",
    "interlude": "Interlude", "interludes": "Interludes",
}


def canonical_division(matched: str) -> str:
    key = matched.strip().lower()
    return _NAMED_CANONICAL.get(key, key.title())
_NUMBER_WORD = r"(?:\d{1,3}|[a-z]+(?:[\s-][a-z]+){0,3})"
_DIVISION_ALTERNATION = "|".join(re.escape(w) for w in division_words())
_PATTERNS: tuple = ()


def _rebuild_patterns() -> None:
    """Recompile the announcement patterns for the current word list.

    Called at import, and again whenever the person using the app adds a word
    their own book uses for its chapters.
    """
    global _DIVISION_ALTERNATION, _PATTERNS
    _DIVISION_ALTERNATION = "|".join(re.escape(w) for w in division_words())
    _PATTERNS = (
        # "Chapter 12", "Chapter Twelve", "Book Two", "Part One", "Stave 3"
        re.compile(rf"\b(?P<kind>{_DIVISION_ALTERNATION})\s+"
                   rf"(?P<number>{_NUMBER_WORD})\b[\s.:,\-\u2013\u2014]*(?P<title>[^.!?,;]*)", re.I),
        # "Prologue", "Epilogue: The End"
        re.compile(rf"\b(?P<kind>{'|'.join(_NAMED_PATTERNS)})\b[\s.:,\-\u2013\u2014]*(?P<title>[^.!?,;]*)", re.I),
        # a bare number then a title -- "1. Broken and Divided", "Twenty-Three."
        # the title is optional: a chapter announced as just "Twenty-Three." is
        # still a chapter. The boundary, pause and sequence tests carry the weight.
        re.compile(rf"(?P<number>{_NUMBER_WORD})\s*[.:),]\s*(?P<title>[^.!?,;]*)", re.I),
        # "Four oaths." -- the reader ran the number and title together and the
        # transcriber wrote no separator. Kept deliberately tight: it must open the
        # line, the title must be one to three words, and a sentence must end right
        # after it, so "Two days after Sadius was found dead," cannot qualify.
        re.compile(rf"^\s*(?P<number>\d{{1,3}}|[a-z]+(?:-[a-z]+)?)\s+"
                   rf"(?P<title>[a-z]+(?:\s+[a-z]+){{0,2}})\s*[.!?]", re.I),
    )


_rebuild_patterns()


@dataclass
class Candidate:
    """A place that sounds like the start of a chapter."""
    time: float
    kind: str = "chapter"
    number: Optional[int] = None
    title: str = ""
    text: str = ""
    after_pause: Optional[float] = None      # duration of the pause before it
    confidence: str = "low"
    #: True when the narrator actually said "Chapter"/"Part"/"Prologue".
    #: A bare "Seventeen." is not explicit and has to earn its place by
    #: fitting the book's rising sequence.
    explicit: bool = False
    #: a named division (Prologue, Epilogue...) rather than a numbered one
    named: bool = False
    #: found part-way along a transcript line rather than at its start, so it
    #: needs a pause to back it up before it can be trusted
    mid_line: bool = False
    #: set when a part title page was folded into this chapter, so the name can
    #: read "Part 1 — Chapter 1: Broken and Divided" instead of nesting
    label_override: str = ""
    #: the name was typed by a person, so nothing may rewrite it
    user_named: bool = False
    #: placed by hand rather than heard, so its name is ours to renumber
    by_hand: bool = False
    #: auto-created from a loaded file boundary (one chapter per file) until
    #: Find Chapters or a manual edit replaces/customises the chapter map
    from_file: bool = False
    #: its "title" was really the rest of a sentence, so it must earn its place
    prose_title: bool = False

    @property
    def label(self) -> str:
        if self.label_override:
            return self.label_override
        # A name typed by hand is the name. Nothing gets prefixed onto it.
        if self.kind == "custom":
            return self.title.strip() or "Untitled chapter"
        if self.named:
            base = canonical_division(self.kind)
        elif self.number is not None:
            base = f"{self.kind.title()} {self.number}"
        else:
            base = self.kind.title()
        title = self.title.strip(" .:,-\u2013\u2014")
        return f"{base}: {title}" if title else base


#: "...," Eilin said -- an attribution, so what precedes it is speech
_ATTRIBUTION = re.compile(
    r"\b(said|asked|replied|answered|whispered|shouted|murmured|repeated|"
    r"agreed|added|continued|snapped|called|muttered)\b", re.I)


def _clean_title(raw: str) -> str:
    """Keep a short opening phrase, not the rest of the paragraph."""
    text = raw.strip()
    if not text:
        return ""
    # a title runs to the first sentence end
    text = re.split(r"(?<=[.!?])\s", text)[0]
    words = text.split()
    if len(words) > 8:
        return ""              # that is narration, not a title
    return text.strip(" .:,-\u2013\u2014")


def parse_announcement(text: str) -> Optional[Candidate]:
    """Read one line as a chapter opening, if it begins with one."""
    found = scan_announcements(text)
    return found[0][1] if found else None


_QUOTES = re.compile(r'["\u201c\u201d\u2018\u2019\u00ab\u00bb]')

#: A mid-line announcement is only believable where a sentence just ended.
#: Without this, every "twenty" inside a paragraph becomes a candidate.
_SENTENCE_END = re.compile(r'[.!?\u201d\u2019"\')\]]\s+$|^$')
#: Whisper prefixes segments with "-" or music notes after a voice/jingle shift
#: (e.g. "- Chapter 1." right after the Audible intro), which is still a line start.
_LINE_PREFIX = re.compile(r'^[\s\-\u2013\u2014\u2022\u266a\u266b*]+$')


def scan_announcements(text: str) -> list:
    """Every chapter opening in a line, as (character offset, candidate).

    Openings are not always at the start of a transcript line. The transcriber
    merges the end of one chapter with the beginning of the next, so the real
    announcement lands mid-line -- in the file this was built against, chapter
    five reads as '"He\'s been murdered." Two. One problem solved.' and an
    anchored pattern cannot see it. One line can also hold two openings, as in
    "Part one, United ... one, broken and divided", where matching only the
    first loses chapter one entirely.
    """
    stripped = (text or "").strip()
    if not stripped:
        return []
    # A transcriber sprinkles quotation marks around headings -- chapter five
    # came through as '"Two." "One problem solved."' -- which breaks both the
    # separator after the number and the sentence-boundary test before it.
    # Blanking them keeps every character offset exactly where it was.
    stripped = _QUOTES.sub(" ", stripped)
    results: list = []
    taken: list = []            # (start, end) spans already claimed
    for pattern in _PATTERNS:
        # Walk the line by hand rather than with finditer, because a match we
        # reject must not consume the text behind it. "track" is a division
        # word, so on the line
        #     "...stopped trying to keep track of things. Chapter 24. ..."
        # the pattern matches "track of things. Chapter 24" with a number of
        # "of things", which is no number at all -- and finditer would then
        # resume past the real announcement, losing chapter 24 entirely.
        position = 0
        while position < len(stripped):
            match = pattern.search(stripped, position)
            if match is None:
                break
            begin, finish = match.span()
            if finish == begin:
                position = begin + 1
                continue
            if any(begin < t_end and t_begin < finish
                   for t_begin, t_end in taken):
                position = begin + 1
                continue        # a longer pattern already claimed these words
            prefix = stripped[:begin]
            at_line_start = prefix.strip() == "" or bool(_LINE_PREFIX.match(prefix))
            if not at_line_start and not _SENTENCE_END.search(prefix):
                # A part title page is read out as one run of commas --
                # "Part one, United, Dalinar, ... one, broken and divided" --
                # so once an explicit division has been seen on this line, a
                # comma is boundary enough for the chapter heading after it.
                after_division = any(
                    c.explicit and not c.named and off < begin
                    for off, c in results)
                if not (after_division
                        and re.search(r"[,;\u2014-]\s+$", stripped[:begin])):
                    position = begin + 1
                    continue    # mid-sentence: not an announcement
            candidate = _candidate_from(match)
            if candidate is None:
                position = begin + 1
                continue
            candidate.mid_line = not at_line_start
            results.append((begin, candidate))
            taken.append((begin, finish))
            position = finish
    results.sort(key=lambda pair: pair[0])
    return results


def _candidate_from(match) -> Optional[Candidate]:
    groups = match.groupdict()
    kind = (groups.get("kind") or "chapter").lower()
    number = None
    if groups.get("number"):
        # "Chapter I" is safe because the word "Chapter" came first
        number = spoken_number(groups["number"],
                               allow_single_roman=bool(groups.get("kind")))
        if number is None:
            return None          # "Part of the reason..." is not "Part One"
        if number <= 0 or number > 400:
            return None
    named = any(re.fullmatch(pattern, kind, re.I)
                for pattern in _NAMED_PATTERNS)
    if not named and number is None:
        return None
    title_text = groups.get("title") or ""
    if _ATTRIBUTION.search(title_text):
        return None          # this is dialogue being attributed to a speaker
    # A transcriber capitalises the start of a sentence, and a heading is read
    # as its own sentence -- "Three. Momentum." So a title that carries on in
    # lower case is not a title at all, it is the rest of somebody's sentence:
    # "one of them", "two dogs", "twelve feet away". Such a candidate is never
    # trusted on its own; it has to fit the book's rising sequence like any
    # bare number.
    first = title_text.strip().split()[:1]
    prose_title = bool(first) and first[0][:1].islower()
    return Candidate(time=0.0, kind=kind, number=number,
                     title="" if prose_title else _clean_title(title_text),
                     text=match.group(0).strip(), named=named,
                     prose_title=prose_title,
                     explicit=bool(groups.get("kind")) and not prose_title)


# ---------------------------------------------------------------------------
# Transcription
# ---------------------------------------------------------------------------

#: name -> (file, rough speed against realtime on Apple Silicon)
WHISPER_MODELS = {
    "tiny.en":  ("ggml-tiny.en.bin", 20.0),
    "base.en":  ("ggml-base.en.bin", 7.0),
    "small.en": ("ggml-small.en.bin", 2.5),
}
DEFAULT_MODEL = "base.en"


def models_dir(app_dir: Path) -> Path:
    return app_dir / ".models"


def model_path(app_dir: Path, name: str = DEFAULT_MODEL) -> Path:
    filename = WHISPER_MODELS.get(name, WHISPER_MODELS[DEFAULT_MODEL])[0]
    return models_dir(app_dir) / filename


def whisper_ready(app_dir: Path, name: str = DEFAULT_MODEL) -> tuple:
    """(usable, explanation) -- so the UI can say exactly what is missing."""
    binary = tool("whisper-cli")
    if not binary:
        if sys.platform == "win32":
            return False, ("whisper-cli.exe was not found in the app's tools "
                           "folder. Reinstalling Audiobook Toolkit restores it.")
        return False, ("whisper-cli is not installed. Install it with:\n"
                       "    brew install whisper-cpp")
    path = model_path(app_dir, name)
    if not path.is_file():
        return False, (f"the {name} model is not downloaded yet "
                       f"({path.name})")
    return True, "ready"


@dataclass
class Segment:
    start: float
    end: float
    text: str


def transcribe(path: Path, model: Path, threads: int = 0,
               log: Optional[Callable] = None,
               should_cancel: Optional[Callable] = None,
               offset: float = 0.0,
               on_progress: Optional[Callable] = None) -> list:
    """Run whisper-cli over one file and return timed segments.

    Whisper needs 16kHz mono, so the file is converted first; that also means a
    .mp3 never has to be decoded twice by the model itself.

    `on_progress(seconds, text)` is called for each segment as it is produced,
    which is what lets the window show where the listening has reached instead
    of sitting still for a minute.
    """
    binary = tool("whisper-cli")
    ffmpeg = tool("ffmpeg")
    if not binary or not ffmpeg or not Path(model).is_file():
        return []
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "audio.wav"
        convert = [ffmpeg, "-v", "quiet", "-y", "-i", str(path),
                   "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)]
        if _run(convert).returncode != 0 or not wav.is_file():
            if log:
                log(f"Could not decode {Path(path).name} for transcription.", "err")
            return []
        if should_cancel and should_cancel():
            return []
        out_base = Path(tmp) / "out"
        cmd = [binary, "-m", str(model), "-f", str(wav),
               "--output-json", "--output-file", str(out_base), "--no-prints"]
        if threads:
            cmd += ["-t", str(threads)]
        # whisper prints each segment as it finishes, so the timestamps in its
        # output tell us how far in it has got -- that is what drives the
        # progress bar, the playhead, and chapters appearing as they are found
        cmd += ["--output-txt"]
        proc = subprocess.Popen([str(c) for c in cmd], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace",
                                bufsize=1, **_no_window_kwargs())
        pattern = re.compile(r"\[(\d+):(\d\d):(\d\d)\.(\d+)\s*-->")
        live: list = []
        try:
            for line in proc.stdout or ():
                if should_cancel and should_cancel():
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except Exception:
                        proc.kill()
                    return []
                found = pattern.search(line)
                if not found:
                    continue
                hours, minutes, secs, frac = found.groups()
                at = (int(hours) * 3600 + int(minutes) * 60 + int(secs)
                      + float(f"0.{frac}"))
                text_part = line.split("]", 1)[-1].strip()
                if on_progress:
                    on_progress(at + offset, text_part)
        except Exception:
            pass
        proc.wait()
        result = out_base.with_suffix(".json")
        if not result.is_file():
            return []
        try:
            data = json.loads(result.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return []
    segments = []
    for entry in data.get("transcription", []):
        offsets = entry.get("offsets") or {}
        start = float(offsets.get("from", 0)) / 1000.0
        end = float(offsets.get("to", 0)) / 1000.0
        segments.append(Segment(start + offset, end + offset,
                                (entry.get("text") or "").strip()))
    return segments


# ---------------------------------------------------------------------------
# Turning transcript + pauses into chapter marks
# ---------------------------------------------------------------------------

def _pause_before(time: float, pauses: list, window: float = SNAP_WINDOW):
    """The pause a chapter announcement most likely follows."""
    best = None
    for pause in pauses:
        # the announcement should begin at or just after the pause ends
        gap = time - pause.end
        if -0.6 <= gap <= window:
            if best is None or pause.duration > best.duration:
                best = pause
    return best


def longest_rising_run(numbered: list) -> list:
    """Keep the longest run whose chapter numbers only ever increase.

    This is what makes a bare "Seventeen." trustworthy. A number spoken in the
    middle of a paragraph will not fit the book's rising sequence, so it falls
    out; a real chapter number does.
    """
    if not numbered:
        return []
    # Longest rising run, and where two runs are equally long the tighter one
    # wins: real chapter numbers count up one at a time, so 1,2,3,4 beats
    # 1,2,3,99 even though both are four marks long. When length and gap tie
    # (for instance a stray bare "1." inside the opening credits competing with
    # an explicit "Chapter 1" five minutes later), prefer the run with more
    # explicit, paused, line-start announcements rather than letting the first
    # hit steal Chapter 1's slot.
    def _quality(c) -> tuple:
        return (
            1 if getattr(c, "explicit", False) else 0,
            1 if getattr(c, "after_pause", None) is not None else 0,
            0 if getattr(c, "mid_line", False) else 1,
        )

    qual = [_quality(c) for c in numbered]
    lengths = [1] * len(numbered)
    gaps = [0] * len(numbered)
    scores = list(qual)
    previous = [-1] * len(numbered)
    for i in range(len(numbered)):
        qi = qual[i]
        for j in range(i):
            if not (numbered[j].number < numbered[i].number
                    and numbered[j].time < numbered[i].time):
                continue
            step = numbered[i].number - numbered[j].number
            sc = (scores[j][0] + qi[0], scores[j][1] + qi[1], scores[j][2] + qi[2])
            better = (lengths[j] + 1, -(gaps[j] + step), sc)
            current = (lengths[i], -gaps[i], scores[i])
            if better > current:
                lengths[i], gaps[i], scores[i], previous[i] = (
                    lengths[j] + 1, gaps[j] + step, sc, j)
    best_end, best_key = -1, None
    for i in range(len(numbered)):
        key = (lengths[i], -gaps[i], scores[i])
        if best_key is None or key > best_key:
            best_key, best_end = key, i
    run, index = [], best_end
    while index >= 0:
        run.append(numbered[index])
        index = previous[index]
    return list(reversed(run))


#: how many chapters may be inferred for one gap before it stops being a gap
MAX_GAP_FILL = 3


def _number_words(value: int) -> list:
    """Every way a transcriber might have written this chapter number."""
    ones = ["", "one", "two", "three", "four", "five", "six", "seven",
            "eight", "nine", "ten", "eleven", "twelve", "thirteen",
            "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
            "nineteen"]
    tens = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
            "eighty", "ninety"]
    forms = [str(value)]
    if value < 20:
        forms.append(ones[value])
    elif value < 100:
        ten, one = divmod(value, 10)
        forms.append(tens[ten] if not one else f"{tens[ten]}-{ones[one]}")
        if one:
            forms.append(f"{tens[ten]} {ones[one]}")
    return [f for f in forms if f]


def fill_sequence_gaps(marks: list, segments: list, pauses: list,
                       limit: int = MAX_GAP_FILL,
                       check_leading: bool = True) -> list:
    """Look again, in the places where a chapter must be.

    Once the surviving marks form a run -- 12, 14, 15 -- the missing number
    and the window it has to lie in are both known exactly. That is a far
    easier question than "is this a chapter?", so the text can be searched
    much more freely here than it could on the first pass: a number spoken
    somewhere between chapters 12 and 14 that reads as "thirteen" is almost
    certainly chapter thirteen.

    Also checks before the first mark when the run starts just past chapter 1
    (e.g. Chapter 2, 3, 4), using stricter phrase matching so ordinary prose
    uses of "one" cannot be mistaken for Chapter 1.
    """
    numbered = sorted((m for m in marks if m.number is not None),
                      key=lambda m: m.time)
    if not numbered:
        return []
    found = []

    # Leading gap: e.g. Chapter 2 is first because Whisper dropped or glued
    # Chapter 1 into the opening intro. Require the division word (or a bare
    # heading after a pause for bare-numbered books) so "one" in prose never
    # triggers a false Chapter 1.
    first = numbered[0]
    if check_leading and 1 < first.number <= limit + 1 and first.time >= 5.0:
        lead_window = [s for s in segments if 0.0 <= s.start < first.time]
        kinds = []
        if first.kind and first.kind.lower() in division_words():
            kinds.append(first.kind.lower())
        for w in division_words():
            if w not in kinds:
                kinds.append(w)
        for number in range(1, first.number):
            forms = _number_words(number)
            phrases = [f"{k} {f}" for k in kinds for f in forms]
            best = None
            for segment in lead_window:
                text = _QUOTES.sub(" ", segment.text or "")
                lowered = text.lower()
                for phrase in phrases:
                    spot = lowered.find(phrase)
                    while spot >= 0:
                        starts_word = spot == 0 or not lowered[spot - 1].isalnum()
                        end = spot + len(phrase)
                        ends_word = end >= len(lowered) or not lowered[end].isalnum()
                        if starts_word and ends_word:
                            share = spot / max(1, len(text))
                            at = segment.start + (segment.end - segment.start) * share
                            if 0.0 <= at < first.time:
                                pause = _pause_before(at, pauses)
                                kind_match = phrase.startswith(f"{first.kind.lower()} ")
                                score = (1 if kind_match else 0,
                                         pause.duration if pause else 0.0)
                                if best is None or score > best[0]:
                                    matched_kind = phrase.rsplit(" ", 1)[0]
                                    best = (score, at, pause, matched_kind)
                        spot = lowered.find(phrase, spot + 1)
            if best is not None:
                _score, at, pause, matched_kind = best
                mark = Candidate(time=at, kind=matched_kind, number=number,
                                 confidence="medium", explicit=True)
                if pause is not None:
                    lead = min(0.4, pause.duration / 3.0)
                    mark.time = max(0.0, pause.end - lead)
                    mark.after_pause = pause.duration
                found.append(mark)

    if len(numbered) < 2:
        return found
    for before, after in zip(numbered, numbered[1:]):
        missing = list(range(before.number + 1, after.number))
        if not missing or len(missing) > limit:
            continue
        window = [s for s in segments if before.time < s.start < after.time]
        for number in missing:
            forms = _number_words(number)
            best = None
            seen: list = []
            for segment in window:
                text = _QUOTES.sub(" ", segment.text or "")
                lowered = text.lower()
                for form in forms:
                    spot = lowered.find(form)
                    while spot >= 0:
                        starts_word = (spot == 0
                                       or not lowered[spot - 1].isalnum())
                        end = spot + len(form)
                        ends_word = (end >= len(lowered)
                                     or not lowered[end].isalnum())
                        # No sentence-boundary test here, unlike the first
                        # pass. We already know which number to look for and
                        # the two chapters it must fall between, so the only
                        # question left is where. On the book this was built
                        # against, chapter thirteen came through as "After
                        # thirteen. Thoughtlessly running headlong..." -- the
                        # tail of the previous sentence glued to the front of
                        # the announcement, which no boundary rule can see
                        # past. A pause behind it is the evidence that counts.
                        if starts_word and ends_word:
                            share = spot / max(1, len(text))
                            at = segment.start + (segment.end - segment.start) * share
                            if before.time < at < after.time:
                                pause = _pause_before(at, pauses)
                                score = (pause.duration if pause else 0.0)
                                seen.append(at)
                                if best is None or score > best[0]:
                                    best = (score, at, pause, seen)
                        spot = lowered.find(form, spot + 1)
            if best is None:
                continue
            if best[0] <= 0.0 and len(best[3]) > 1:
                # several mentions and none of them follows a pause: this is
                # prose talking about the number, not announcing a chapter
                continue
            _score, at, pause, _all = best
            mark = Candidate(time=at, kind="chapter", number=number,
                             confidence="low", explicit=False)
            if pause is not None:
                lead = min(0.4, pause.duration / 3.0)
                mark.time = max(0.0, pause.end - lead)
                mark.after_pause = pause.duration
                mark.confidence = "medium"
            found.append(mark)
    return found


def collapse_opening_to_prologue(marks: list, min_lead: float = 1.0) -> list:
    """Make everything before the first chapter (#1) a single Prologue at 0:00.

    Audiobooks routinely open with publisher credits, intro music, a
    dedication, an unannounced prologue, or a stray division mention before
    Chapter 1 (or whatever division word starts the book: Part 1, Book 1,
    Episode 1, etc.). Leaving 0:00 unmarked silently exports an unnamed
    "Opening" track, and keeping multiple pre-chapter-1 marks clutters the
    start of the book. Collapsing everything before the first #1 mark into one
    Prologue at 0:00 keeps Chapter 1 clean and makes the prologue visible and
    editable in the chapter list.
    """
    ordered = sorted(marks, key=lambda m: m.time)
    if not ordered:
        return []

    def is_outer_division(c) -> bool:
        return (c.explicit and not c.named
                and (c.kind or "").lower() in ("part", "book", "volume"))

    # If the book has a main chapter stream (Chapter 1, Episode 1, bare 1.,
    # or a merged "Part 1 — Chapter 1" whose kind is "chapter"), treat that
    # stream's #1 as Chapter 1 so a stray "Book 1" in the Audible credits is
    # absorbed into the Prologue. Only treat Part 1 / Book 1 / Volume 1 as
    # Chapter 1 when those are the book's own chapters.
    has_main_chapters = any(
        m.number is not None and not is_outer_division(m) for m in ordered
    )
    first_idx = None
    for i, mark in enumerate(ordered):
        if mark.number != 1:
            continue
        if has_main_chapters and is_outer_division(mark):
            continue
        first_idx = i
        break

    if first_idx is None:
        return ordered

    first = ordered[first_idx]
    tail = ordered[first_idx:]
    if first.time < min_lead:
        return tail

    prologue = Candidate(
        time=0.0,
        kind="prologue",
        named=True,
        explicit=True,
        confidence="high",
    )
    return [prologue] + tail


def find_chapters(segments: list, pauses: list,
                  require_pause: bool = True,
                  add_prologue: bool = True) -> list:
    """Chapter marks, snapped to the pause they follow, in time order."""
    raw = []
    for segment in segments:
        text = segment.text or ""
        span = max(0.0, segment.end - segment.start)
        for offset, candidate in scan_announcements(text):
            # a match part-way along the line happened part-way through the
            # spoken segment, so place it there rather than at the line's start
            share = (offset / len(text)) if text else 0.0
            candidate.time = segment.start + span * share
            raw.append(candidate)
    for candidate in raw:
        pause = _pause_before(candidate.time, pauses)
        candidate.after_pause = pause.duration if pause else None
        # Cut inside the pause but close to its end: a chapter should open
        # with a short breath, not with two seconds of the previous chapter's
        # silence. Trailing silence stays with the chapter it belongs to.
        if pause is not None:
            lead = min(0.4, pause.duration / 3.0)
            candidate.time = max(0.0, pause.end - lead)

    # a named division has to sit where that division belongs
    span_end = max((s.end for s in segments), default=0.0) or 1.0
    def plausible(candidate) -> bool:
        window = NAMED_POSITION.get(candidate.kind.lower())
        if window is None:
            return True
        share = candidate.time / span_end
        return window[0] <= share <= window[1]

    named = [c for c in raw if c.number is None and plausible(c)]
    # An announcement that names its division ("Chapter Seventeen") is
    # trustworthy by itself, so it does not have to fit the sequence -- which
    # is what lets a book that restarts numbering in each Part keep all of its
    # chapters. A bare "Seventeen." has no such backing and still must fit.
    # Every numbered candidate faces the rising-sequence test, including an
    # explicitly announced "Chapter Six". Letting those bypass it was the one
    # real hole: a number spoken in passing is transcribed exactly like a
    # heading, and on a real 14-hour book that put four chapters in the list
    # that were duplicates of numbers already used.
    #
    # The reason for the old bypass was a book that restarts its numbering
    # inside each part, so the sequence is allowed to reset -- but only where
    # a part was actually announced, not wherever a stray number would like it
    # to.
    # Parts and books count in their own series -- Part One holds Chapters One
    # to Six -- so they are judged among themselves and must not compete with
    # the chapter numbering.
    def is_division(candidate) -> bool:
        return (candidate.explicit
                and candidate.kind.lower() in ("part", "book", "volume"))

    divisions = longest_rising_run(
        [c for c in raw if c.number is not None and is_division(c)])
    numbered = [c for c in raw if c.number is not None and not is_division(c)]
    resets = sorted(c.time for c in divisions)
    kept = list(divisions)
    for start, finish in zip([0.0] + resets, resets + [float("inf")]):
        stretch = [c for c in numbered if start <= c.time < finish]
        kept.extend(longest_rising_run(stretch))

    for candidate in kept:
        explicit = candidate.explicit
        if explicit and candidate.after_pause:
            candidate.confidence = "high"
        elif explicit or candidate.after_pause:
            candidate.confidence = "medium"
        else:
            candidate.confidence = "low"
    for candidate in named:
        candidate.confidence = "high" if candidate.after_pause else "medium"

    # A second look, now that the sequence says where a chapter has to be.
    kept.extend(fill_sequence_gaps(kept, segments, pauses,
                                   check_leading=add_prologue))

    marks = kept + named
    # Requiring a pause is what keeps a number spoken mid-sentence out of the
    # results -- but a heavily compressed recording can have no detectable
    # pauses at all, and then this would throw away every real chapter too.
    # Also keep explicit strong divisions ("Chapter 1", "Part 1") that already
    # survived the rising-sequence check: intro music or Audible credits often
    # run straight into "Chapter 1" on the same transcript line with no silence
    # gap long enough to count as a pause.
    if require_pause and pauses:
        marks = [c for c in marks
                 if c.after_pause is not None or c.time <= 1.0
                 or not c.mid_line
                 or (c.explicit and is_strong_division(c.kind))]
    marks.sort(key=lambda c: c.time)
    # A part title page ("Part One. United. Dalinar...") is read out just
    # before the part's first chapter. Two marks a few seconds apart would
    # make a ten-second file of the title page alone, when what is wanted is
    # one file per chapter -- so keep the earlier boundary and give it the
    # chapter's name.
    merged: list = []
    for mark in marks:
        if (merged and merged[-1].explicit and not merged[-1].named
                and merged[-1].kind in ("part", "book", "volume")
                and mark.number is not None
                and mark.time - merged[-1].time <= PART_PAGE_WINDOW):
            head = merged[-1]
            mark.label_override = f"{head.label} — {mark.label}"
            mark.time = head.time
            merged[-1] = mark
            continue
        merged.append(mark)
    marks = merged
    # drop marks that land almost on top of each other
    deduped = []
    for mark in marks:
        if deduped and mark.time - deduped[-1].time < 2.0:
            if mark.confidence == "high" and deduped[-1].confidence != "high":
                deduped[-1] = mark
            continue
        deduped.append(mark)
    if add_prologue:
        deduped = collapse_opening_to_prologue(deduped)
    return deduped


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------

@dataclass
class Piece:
    """One chapter to be written out."""
    index: int
    start: float
    end: Optional[float]         # None means "to the end of the file"
    label: str
    source: Path

    @property
    def duration(self) -> Optional[float]:
        return None if self.end is None else max(0.0, self.end - self.start)


# ---------------------------------------------------------------------------
# Levels
# ---------------------------------------------------------------------------

@dataclass
class Loudness:
    integrated: Optional[float] = None      # LUFS
    true_peak: Optional[float] = None       # dBTP
    range: Optional[float] = None           # LU

    @property
    def known(self) -> bool:
        return self.integrated is not None

    def describe(self) -> str:
        if not self.known:
            return "not measured"
        parts = [f"{self.integrated:.1f} LUFS"]
        if self.true_peak is not None:
            parts.append(f"peak {self.true_peak:.1f} dB")
        if self.range is not None:
            parts.append(f"range {self.range:.1f} LU")
        return ", ".join(parts)

    def verdict(self, target: float = TARGET_LUFS) -> str:
        if not self.known:
            return ""
        off = self.integrated - target
        if abs(off) < 1.5:
            return "already about right"
        return f"{abs(off):.1f} LU too {'loud' if off > 0 else 'quiet'}"


_LOUDNORM_KEYS = {
    "input_i": "integrated", "input_tp": "true_peak", "input_lra": "range",
}


def measure_loudness(path: Path, ffmpeg: Optional[str] = None,
                     start: float = 0.0, duration: Optional[float] = None) -> Loudness:
    """Read a file's real loudness with the EBU R128 meter in ffmpeg."""
    ffmpeg = ffmpeg or tool("ffmpeg")
    if not ffmpeg:
        return Loudness()
    cmd = [ffmpeg, "-v", "info", "-nostats"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-i", str(path), "-map", "0:a:0", "-af",
            f"loudnorm=I={TARGET_LUFS}:TP={TARGET_PEAK}:print_format=json",
            "-f", "null", "-"]
    blob = _run(cmd).stderr.decode("utf-8", "replace")
    start_brace = blob.rfind("{")
    end_brace = blob.rfind("}")
    if start_brace < 0 or end_brace < start_brace:
        return Loudness()
    try:
        data = json.loads(blob[start_brace:end_brace + 1])
    except Exception:
        return Loudness()
    found = Loudness()
    for key, attribute in _LOUDNORM_KEYS.items():
        raw = data.get(key)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            setattr(found, attribute, value)
    return found


@dataclass
class LevelSettings:
    """What to do to the audio. Nothing on means a lossless stream copy."""
    normalise: bool = False
    target_lufs: float = TARGET_LUFS
    gain_db: float = 0.0
    high_pass: bool = False          # cuts rumble and handling noise
    high_pass_hz: int = 80
    low_pass: bool = False           # tames hiss
    low_pass_hz: int = 12000
    compress: bool = False           # evens out uneven narration
    fade: bool = False
    fade_seconds: float = 0.25

    @property
    def touches_audio(self) -> bool:
        return bool(self.normalise or self.high_pass or self.low_pass
                    or self.compress or self.fade or abs(self.gain_db) > 0.01)

    def summary(self) -> str:
        if not self.touches_audio:
            return "lossless copy — audio untouched"
        bits = []
        if self.normalise:
            bits.append(f"normalise to {self.target_lufs:.0f} LUFS")
        if abs(self.gain_db) > 0.01:
            bits.append(f"{self.gain_db:+.1f} dB gain")
        if self.high_pass:
            bits.append(f"high-pass {self.high_pass_hz} Hz")
        if self.low_pass:
            bits.append(f"low-pass {self.low_pass_hz} Hz")
        if self.compress:
            bits.append("compress")
        if self.fade:
            bits.append(f"{self.fade_seconds:.2f}s fades")
        return ", ".join(bits) + " (re-encodes)"


def level_filter(settings: LevelSettings, measured: Optional[Loudness] = None,
                 duration: Optional[float] = None) -> str:
    """The ffmpeg -af chain for these settings, in a sensible order."""
    chain = []
    if settings.high_pass:
        chain.append(f"highpass=f={int(settings.high_pass_hz)}")
    if settings.low_pass:
        chain.append(f"lowpass=f={int(settings.low_pass_hz)}")
    if abs(settings.gain_db) > 0.01:
        chain.append(f"volume={settings.gain_db:.2f}dB")
    if settings.compress:
        # gentle: audiobooks suffer from heavy compression
        chain.append("acompressor=threshold=-20dB:ratio=3:attack=20:"
                     "release=250:makeup=1")
    if settings.normalise:
        target = f"I={settings.target_lufs}:TP={TARGET_PEAK}:LRA=11"
        if measured is not None and measured.known:
            # a second pass with the real measurements is accurate in one go;
            # single-pass loudnorm only approximates as it streams
            parts = [target, f"measured_I={measured.integrated}"]
            if measured.true_peak is not None:
                parts.append(f"measured_TP={measured.true_peak}")
            if measured.range is not None:
                parts.append(f"measured_LRA={measured.range}")
            parts.append("linear=true")
            chain.append("loudnorm=" + ":".join(parts))
        else:
            chain.append("loudnorm=" + target)
    if settings.fade:
        seconds = max(0.01, settings.fade_seconds)
        chain.append(f"afade=t=in:st=0:d={seconds:.3f}")
        if duration and duration > seconds * 2:
            chain.append(f"afade=t=out:st={duration - seconds:.3f}:d={seconds:.3f}")
    return ",".join(chain)


# ---------------------------------------------------------------------------
# Several files as one continuous recording
#
# A chapter does not respect file boundaries: an audiobook downloaded in parts
# routinely ends one file halfway through a chapter and carries on in the next.
# So the whole set is laid end to end and everything -- pauses, transcript,
# chapter marks, cuts -- works in timeline seconds. A chapter that crosses a
# join is written by cutting each side and concatenating them into one file.
# ---------------------------------------------------------------------------

@dataclass
class Clip:
    """One source file, and where it sits on the timeline."""
    path: Path
    duration: float = 0.0
    offset: float = 0.0
    envelope: Optional[Envelope] = None
    pauses: list = field(default_factory=list)
    segments: list = field(default_factory=list)
    loudness: Optional[Loudness] = None
    #: read once, in the background, when the file is first opened. Asking
    #: ffprobe again on every redraw cost half the main thread during a scan.
    has_cover: bool = False
    #: cached MediaInfo from probe_media so title/author/cover and 1-per-file
    #: M4B builds reuse the same probe without re-running ffprobe.
    info: object = None

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def end(self) -> float:
        return self.offset + self.duration


@dataclass
class Span:
    """A stretch of one source file."""
    source: Path
    start: float
    end: Optional[float]

    @property
    def duration(self) -> Optional[float]:
        return None if self.end is None else max(0.0, self.end - self.start)


class Timeline:
    """The loaded files in order, addressed as one recording."""

    def __init__(self, clips: Optional[list] = None):
        self.clips = list(clips or [])
        self.restack()

    def restack(self) -> None:
        offset = 0.0
        for clip in self.clips:
            clip.offset = offset
            offset += max(0.0, clip.duration)

    @property
    def total(self) -> float:
        return sum(max(0.0, c.duration) for c in self.clips)

    @property
    def ready(self) -> bool:
        return bool(self.clips) and all(c.envelope is not None for c in self.clips)

    @property
    def joins(self) -> list:
        """Where one file ends and the next begins, in timeline seconds."""
        return [c.offset for c in self.clips[1:]]

    def locate(self, when: float) -> tuple:
        """(clip, seconds within that clip) for a timeline position."""
        for clip in self.clips:
            if clip.offset <= when < clip.end or clip is self.clips[-1]:
                return clip, max(0.0, min(clip.duration, when - clip.offset))
        return (None, 0.0)

    def spans(self, start: float, end: Optional[float]) -> list:
        """The pieces of each file covered by a timeline range."""
        finish = self.total if end is None else min(end, self.total)
        out = []
        for clip in self.clips:
            if clip.duration <= 0:
                continue
            lo = max(start, clip.offset)
            hi = min(finish, clip.end)
            if hi - lo <= 0.02:
                continue
            out.append(Span(source=clip.path,
                            start=lo - clip.offset,
                            end=hi - clip.offset))
        return out

    # -- the combined views the UI and the finder need --------------------
    def envelope(self, hop: float = ENVELOPE_HOP) -> Envelope:
        key = (hop, tuple(
            (id(clip.envelope), len(clip.envelope.values) if clip.envelope else 0)
            for clip in self.clips))
        cached = getattr(self, "_envelope_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        values = []
        for clip in self.clips:
            if clip.envelope is None:
                continue
            values.extend(clip.envelope.values)
        env = Envelope(values, hop)
        self._envelope_cache = (key, env)
        return env

    def pauses(self) -> list:
        key = tuple(
            (id(clip), round(clip.offset, 3), id(clip.pauses), len(clip.pauses))
            for clip in self.clips)
        cached = getattr(self, "_pauses_cache", None)
        if cached is not None and cached[0] == key:
            return list(cached[1])
        out = []
        for clip in self.clips:
            for pause in clip.pauses:
                out.append(Pause(pause.start + clip.offset,
                                 pause.end + clip.offset))
        self._pauses_cache = (key, out)
        return list(out)

    def segments(self) -> list:
        out = []
        for clip in self.clips:
            for segment in clip.segments:
                out.append(Segment(segment.start + clip.offset,
                                   segment.end + clip.offset, segment.text))
        out.sort(key=lambda s: s.start)
        return out


#: how much audio either side of a join to re-read as one piece, so an
#: announcement that is itself cut in half by the file boundary is still heard
SEAM_WINDOW = 20.0


def seam_segments(timeline: Timeline, model: Path,
                  should_cancel: Optional[Callable] = None) -> list:
    """Transcribe across each join, where per-file passes are blind.

    Whisper sees one file at a time, so a chapter announced right on a file
    boundary comes out as two half-words and is missed by both passes. Reading
    a window that straddles the join catches it.
    """
    if len(timeline.clips) < 2:
        return []
    ffmpeg = tool("ffmpeg")
    if not ffmpeg:
        return []
    found = []
    for join in timeline.joins:
        if should_cancel and should_cancel():
            return found
        start = max(0.0, join - SEAM_WINDOW)
        end = min(timeline.total, join + SEAM_WINDOW)
        spans = timeline.spans(start, end)
        if len(spans) < 2:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for index, span in enumerate(spans):
                part = Path(tmp) / f"seam{index}.wav"
                cut = [ffmpeg, "-y", "-v", "error", "-ss", f"{span.start:.3f}"]
                if span.end is not None:
                    cut += ["-to", f"{span.end:.3f}"]
                cut += ["-i", str(span.source), "-map", "0:a:0", "-vn",
                        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                        str(part)]
                if _run(cut).returncode == 0 and part.is_file():
                    parts.append(part)
            if len(parts) < 2:
                continue
            listing = Path(tmp) / "seam.txt"
            listing.write_text("".join(
                f"file '{Path(p).resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n"
                for p in parts), encoding="utf-8")
            joined = Path(tmp) / "seam.wav"
            if _run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                     "-i", str(listing), "-c", "copy", str(joined)]).returncode != 0:
                continue
            for segment in transcribe(joined, model,
                                      should_cancel=should_cancel,
                                      offset=start):
                found.append(segment)
    return found


def _extract_audio_window(timeline: Timeline, start: float, finish: float,
                          tmp: Path, prefix: str,
                          ffmpeg: str) -> Optional[Path]:
    """Slice [start, finish] from `timeline` into a single 16 kHz mono WAV."""
    spans = timeline.spans(start, finish)
    if not spans:
        return None
    parts = []
    for index, span in enumerate(spans):
        part = tmp / f"{prefix}{index}.wav"
        cut = [ffmpeg, "-y", "-v", "error", "-ss", f"{span.start:.3f}"]
        if span.end is not None:
            cut += ["-to", f"{span.end:.3f}"]
        cut += ["-i", str(span.source), "-map", "0:a:0", "-vn",
                "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(part)]
        if _run(cut).returncode == 0 and part.is_file():
            parts.append(part)
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    listing = tmp / f"{prefix}.txt"
    write_concat_list(listing, parts)
    window = tmp / f"{prefix}.wav"
    if _run([ffmpeg, "-y", "-v", "error", "-f", "concat",
             "-safe", "0", "-i", str(listing), "-c", "copy",
             str(window)]).returncode != 0:
        return None
    return window


def _select_opening_pauses(pauses: list, before_time: float,
                           max_probes: int = 12) -> list:
    """Pick the silence pauses before `before_time` most likely to precede Chapter 1.

    Intro music/credits before Chapter 1 usually end in a prominent silence
    pause (0.8-3s) within the first couple of minutes, or right after a
    prologue. Checking the early intro pauses and the longest pauses first
    recovers Chapter 1 on the very first 15-second probe on typical audiobooks.
    """
    eligible = [p for p in pauses if 0.0 <= p.start and p.end < before_time]
    if not eligible:
        return []
    early = [p for p in eligible if p.start < min(90.0, before_time)
             and p.duration >= 0.45][:3]
    longest = sorted((p for p in eligible if p.duration >= 0.65),
                     key=lambda p: (-p.duration, p.start))
    chosen: list = []
    seen: set = set()
    # Try the longest pause in the opening 90s first (intro-music cutoff), then
    # the remaining longest pauses across the pre-Chapter-2 span, then any
    # shorter early pauses.
    early_by_len = sorted(early, key=lambda p: (-p.duration, p.start))
    for pool in (early_by_len, longest, early):
        for p in pool:
            key = (round(p.start, 2), round(p.end, 2))
            if key in seen:
                continue
            seen.add(key)
            chosen.append(p)
            if len(chosen) >= max_probes:
                return chosen
    return chosen


def probe_opening_pauses(timeline: Timeline, before_time: float,
                         wanted: Iterable[int], model: Path,
                         pauses: Optional[list] = None,
                         should_cancel: Optional[Callable] = None,
                         max_probes: int = 12,
                         snippet_seconds: float = 15.0) -> tuple:
    """Re-transcribe short clips starting inside silence pauses before `before_time`.

    Whisper's first 30-second Mel window routinely swallows short opening
    announcements like "Chapter 1" when a file starts with intro music or a
    publisher jingle: measured on Fool Moon, 16 seconds of intro music plus a
    2.25-second silence made Whisper skip straight to 20.75s under every flag
    combination, dropping "Chapter 1" at 18.75s completely. Starting a short
    clip inside the silence pause just before speech resumes (pause.end - 0.4s)
    bypasses the intro music and recovers "Chapter 1" in under a second.

    Returns `(candidates, segments)` for the chapters recovered.
    """
    ffmpeg = tool("ffmpeg")
    wanted_set = set(wanted)
    if not ffmpeg or not Path(model).is_file() or not wanted_set:
        return [], []
    all_pauses = timeline.pauses() if pauses is None else list(pauses)
    probes = _select_opening_pauses(all_pauses, before_time,
                                    max_probes=max_probes)
    if not probes:
        return [], []

    remaining = set(wanted_set)
    best_by_num: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        for idx, pause in enumerate(probes):
            if not remaining or (should_cancel and should_cancel()):
                break
            clip_start = max(pause.start, pause.end - 0.4)
            clip_end = min(before_time, clip_start + snippet_seconds)
            if clip_end - clip_start < 1.5:
                continue
            wav = _extract_audio_window(
                timeline, clip_start, clip_end, tmp_path, f"open{idx}_", ffmpeg)
            if wav is None:
                continue
            fresh = transcribe(wav, model, should_cancel=should_cancel,
                               offset=clip_start)
            for segment in fresh:
                text = segment.text or ""
                for offset, candidate in scan_announcements(text):
                    if candidate.number not in wanted_set:
                        continue
                    share = (offset / len(text)) if text else 0.0
                    at = segment.start + (segment.end - segment.start) * share
                    if not (0.0 <= at < before_time):
                        continue
                    snapped = _pause_before(at, all_pauses) or pause
                    lead = min(0.4, snapped.duration / 3.0)
                    candidate.time = max(0.0, snapped.end - lead)
                    candidate.after_pause = snapped.duration
                    candidate.confidence = "high" if candidate.explicit else "medium"
                    score = (1 if candidate.explicit else 0,
                             1 if snapped is not None else 0,
                             0 if candidate.mid_line else 1)
                    prev = best_by_num.get(candidate.number)
                    if prev is None or score > prev[0]:
                        best_by_num[candidate.number] = (score, candidate, segment)
                    if candidate.explicit:
                        remaining.discard(candidate.number)

    found_marks = []
    found_segments = []
    for num in sorted(best_by_num):
        _score, cand, seg = best_by_num[num]
        found_marks.append(cand)
        found_segments.append(seg)
    return found_marks, found_segments


def relisten_for_gaps(timeline: Timeline, marks: list, model: Path,
                      log: Optional[Callable] = None,
                      should_cancel: Optional[Callable] = None,
                      limit: int = MAX_GAP_FILL,
                      check_leading: bool = True) -> list:
    """Transcribe the gaps again, on their own, and look for what is missing.

    A transcriber reading a whole hour-long file quietly drops short
    utterances. Measured on a real book: reading the full file produced
    "...keep track of things." straight into "The touch of very warm...",
    while reading a shorter stretch of the same audio produced "...keep track
    of things. Chapter 24. The touch of ve..." -- the announcement was there
    all along and simply went unwritten.

    So where the sequence proves a chapter is missing, that stretch is read
    again by itself. It costs only the gaps, and it recovers announcements the
    first pass could not see at any threshold.
    """
    ffmpeg = tool("ffmpeg")
    if not ffmpeg or not Path(model).is_file():
        return []
    numbered = sorted((m for m in marks if m.number is not None),
                      key=lambda m: m.time)
    if not numbered:
        return []
    windows = []
    first = numbered[0]
    if check_leading and 1 < first.number <= limit + 1 and first.time >= 5.0:
        windows.append(("the start", first.label, 0.0, first.time,
                        list(range(1, first.number)), True))
    for before, after in zip(numbered, numbered[1:]):
        missing = list(range(before.number + 1, after.number))
        if missing and len(missing) <= limit and after.time - before.time >= 5.0:
            windows.append((before.label, after.label, before.time, after.time,
                            missing, False))
    found: list = []
    for before_label, after_label, start, finish, missing, is_leading in windows:
        if should_cancel and should_cancel():
            return found
        if log:
            log(f"  listening again between {before_label} and {after_label} "
                f"for chapter {', '.join(str(n) for n in missing)}", "info")
        if is_leading:
            # First probe short windows starting inside silence pauses after
            # intro music/credits; starting at 0:00 repeats the exact music
            # poisoning that caused Whisper to drop Chapter 1 on pass 1.
            probed, _segs = probe_opening_pauses(
                timeline, finish, missing, model,
                should_cancel=should_cancel)
            for candidate in probed:
                found.append(candidate)
                if log:
                    log(f"    found {candidate.label} on the second listen", "ok")
            recovered_nums = {c.number for c in probed}
            missing = [n for n in missing if n not in recovered_nums]
            if not missing:
                continue
        with tempfile.TemporaryDirectory() as tmp:
            window = _extract_audio_window(
                timeline, start, finish, Path(tmp), "gap", ffmpeg)
            if window is None:
                continue
            fresh = transcribe(window, model, should_cancel=should_cancel,
                               offset=start)
        if not fresh:
            continue
        wanted = set(missing)
        best_by_num: dict = {}
        for segment in fresh:
            for _offset, candidate in scan_announcements(segment.text or ""):
                if candidate.number not in wanted:
                    continue
                share = 0.0
                text = segment.text or ""
                if text:
                    share = _offset / len(text)
                at = segment.start + (segment.end - segment.start) * share
                if is_leading:
                    if not (0.0 <= at < finish):
                        continue
                elif not (start < at < finish):
                    continue
                pause = _pause_before(at, timeline.pauses())
                candidate.time = at
                candidate.confidence = "medium"
                if pause is not None:
                    lead = min(0.4, pause.duration / 3.0)
                    candidate.time = max(0.0, pause.end - lead)
                    candidate.after_pause = pause.duration
                    candidate.confidence = "high"
                score = (1 if candidate.explicit else 0,
                         1 if pause is not None else 0,
                         0 if candidate.mid_line else 1)
                prev = best_by_num.get(candidate.number)
                if prev is None or score > prev[0]:
                    best_by_num[candidate.number] = (score, candidate)
        for num in missing:
            picked = best_by_num.get(num)
            if picked is None:
                continue
            candidate = picked[1]
            found.append(candidate)
            if log:
                log(f"    found {candidate.label} on the second listen", "ok")
    return found


def build_timeline_pieces(timeline: Timeline, marks: list) -> list:
    """Chapters as pieces, each carrying every file span it is made of."""
    times = sorted({round(max(0.0, m.time if hasattr(m, "time") else m), 3)
                    for m in marks})
    labels = {round(max(0.0, m.time), 3): m.label
              for m in marks if hasattr(m, "time")}
    first_mark = min((m for m in marks if hasattr(m, "time")),
                     key=lambda m: m.time, default=None)
    has_prologue = any(
        hasattr(m, "label") and m.label.lower().startswith("prolog")
        for m in marks
    )
    lead_label = (
        "Prologue"
        if (first_mark is not None and getattr(first_mark, "number", None) == 1
            and not has_prologue)
        else "Opening"
    )
    if not times or times[0] > 0.5:
        times.insert(0, 0.0)
    pieces = []
    for i, start in enumerate(times):
        end = times[i + 1] if i + 1 < len(times) else None
        finish = timeline.total if end is None else end
        if finish - start < 1.0:
            continue
        spans = timeline.spans(start, end)
        if not spans:
            continue
        label = labels.get(start) or (f"Part {i + 1}" if i else lead_label)
        pieces.append(TimelinePiece(index=len(pieces) + 1, label=label,
                                    spans=spans, start=start, end=end))
    return pieces


@dataclass
class TimelinePiece:
    index: int
    label: str
    spans: list
    start: float
    end: Optional[float]

    @property
    def duration(self) -> Optional[float]:
        return None if self.end is None else max(0.0, self.end - self.start)

    @property
    def crosses_files(self) -> bool:
        return len({str(s.source) for s in self.spans}) > 1


def span_command(span: Span, destination: Path, audio_filter: str = "",
                 ffmpeg: Optional[str] = None, title: str = "",
                 track: Optional[int] = None) -> list:
    """Cut one span out of one file, naming it if a title is given."""
    ffmpeg = ffmpeg or tool("ffmpeg") or "ffmpeg"
    cmd = [ffmpeg, "-y", "-v", "error", "-ss", f"{span.start:.3f}"]
    if span.end is not None:
        cmd += ["-to", f"{span.end:.3f}"]
    cmd += ["-i", str(span.source), "-map", "0:a:0", "-vn"]
    if audio_filter:
        cmd += ["-af", audio_filter, "-c:a", "libmp3lame", "-q:a", "2"]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-map_metadata", "0"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    if track is not None:
        cmd += ["-metadata", f"track={track}"]
    cmd += ["-avoid_negative_ts", "make_zero", str(destination)]
    return cmd


def audio_shape(path: Path) -> tuple:
    """(codec, sample rate, channels) -- concatenation needs these to match."""
    ffprobe = tool("ffprobe")
    if not ffprobe:
        return (None, None, None)
    done = _run([ffprobe, "-v", "quiet", "-select_streams", "a:0",
                 "-show_entries", "stream=codec_name,sample_rate,channels",
                 "-of", "default=nw=1:nk=1", str(path)])
    lines = done.stdout.decode("utf-8", "replace").split()
    if len(lines) < 3:
        return (None, None, None)
    return (lines[0], lines[1], lines[2])


def shapes_match(paths: Iterable[Path]) -> bool:
    shapes = {audio_shape(p) for p in paths}
    shapes.discard((None, None, None))
    return len(shapes) <= 1


def write_concat_list(destination: Path, paths: Iterable[Path]) -> None:
    """An FFmpeg concat demuxer list. Kept here rather than imported from the
    app so this module stays usable on its own (and testable without Tk)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with open(destination, "w", encoding="utf-8") as handle:
        for path in paths:
            escaped = Path(path).resolve().as_posix().replace("'", "'\\''")
            handle.write(f"file '{escaped}'\n")


def concat_command(parts: list, listing: Path, destination: Path,
                   reencode: bool = False, ffmpeg: Optional[str] = None) -> list:
    """Join already-cut parts into the one file a chapter should be."""
    ffmpeg = ffmpeg or tool("ffmpeg") or "ffmpeg"
    write_concat_list(listing, parts)
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
           "-i", str(listing)]
    if reencode:
        cmd += ["-c:a", "libmp3lame", "-q:a", "2"]
    else:
        cmd += ["-c", "copy"]
    cmd += [str(destination)]
    return cmd


# ---------------------------------------------------------------------------
# Smart chapter renumbering & bulk renaming
# ---------------------------------------------------------------------------

_CHAPTER_LABEL_RE = re.compile(
    r"^(?P<prefix>[A-Za-z][A-Za-z.\s'-]*?)\s+(?P<num>\d+)"
    r"(?:(?P<sep>\s*[:.\-\u2013\u2014]\s*)(?P<tail>.+))?\s*$"
)
_INTRO_DIVISION_NAMES = frozenset({
    "prologue", "prolog", "opening", "intro", "introduction",
    "preface", "foreword", "forward", "dedication", "prelude",
    "author's note", "authors note",
})
_SPECIAL_DIVISION_NAMES = _INTRO_DIVISION_NAMES | frozenset({
    "epilogue", "epilog", "afterword", "afterward",
    "acknowledgements", "acknowledgments", "acknowledgement", "acknowledgment",
    "appendix", "postscript", "coda", "endnote", "endnotes",
    "interlude", "interludes",
})


def _division_head(label: str) -> str:
    """Base heading before any subtitle separator ('Prologue: To Weep' -> 'prologue')."""
    text = (label or "").strip()
    head = re.split(r"\s*[:\-\u2013\u2014]\s*", text, maxsplit=1)[0]
    return head.strip().lower()


def is_intro_division_label(label: str) -> bool:
    """True for opening sections that sit before Chapter 1 (Prologue, Opening...)."""
    return _division_head(label) in _INTRO_DIVISION_NAMES


def is_special_division_label(label: str) -> bool:
    """True for named non-numbered divisions (Prologue, Epilogue, Interlude...)."""
    return _division_head(label) in _SPECIAL_DIVISION_NAMES


def _is_part_reset_label(label: str) -> bool:
    """True for merged part-and-chapter headings like 'Part 2 — Chapter 1'."""
    return " — " in (label or "")


def parse_chapter_label(label: str) -> Optional[tuple]:
    """Read '(prefix, number, sep, subtitle)' from a numbered chapter label.

    Returns None for named divisions ('Prologue', 'Epilogue'), merged part
    resets ('Part 2 — Chapter 1'), or free-form titles ('Typed By Me').
    """
    text = (label or "").strip()
    if not text or _is_part_reset_label(text) or is_special_division_label(text):
        return None
    match = _CHAPTER_LABEL_RE.match(text)
    if not match:
        return None
    prefix = match.group("prefix").strip()
    if not prefix or prefix.lower() in _SPECIAL_DIVISION_NAMES:
        return None
    num = int(match.group("num"))
    sep = match.group("sep") or ""
    tail = (match.group("tail") or "").strip()
    return (prefix, num, sep, tail)


def _apply_numbered_label(mark: Candidate, prefix: str, number: int,
                          sep: str = "", tail: str = "") -> None:
    """Update `mark` in place so its `.label` carries `prefix`, `number`, and subtitle."""
    full = f"{prefix} {number}{sep}{tail}" if tail else f"{prefix} {number}"
    mark.label_override = ""
    mark.kind = "custom"
    mark.named = True
    mark.number = number
    mark.title = full
    mark.from_file = False


def _make_prologue_mark(mark: Candidate) -> None:
    """Convert `mark` in place into a clean Prologue heading."""
    mark.kind = "prologue"
    mark.named = True
    mark.number = None
    mark.title = ""
    mark.label_override = ""
    mark.user_named = False
    mark.by_hand = False
    mark.from_file = False


def _ripple_numbered_from(ordered: list, start_idx: int, next_num: int,
                          prefix: str) -> list:
    """Renumber numbered marks from `start_idx` upward starting at `next_num`.

    Stops at merged Part resets ('Part 2 — Chapter 1') and skips named
    divisions ('Interlude', 'Epilogue') so they keep their own titles.
    Returns the list of indices whose labels actually changed.
    """
    changed = []
    num = next_num
    for j in range(start_idx, len(ordered)):
        m = ordered[j]
        lbl = m.label
        if _is_part_reset_label(lbl):
            break
        if is_special_division_label(lbl):
            continue
        parsed = parse_chapter_label(lbl)
        if parsed is None:
            continue
        p_prefix, p_num, p_sep, p_tail = parsed
        if p_prefix.lower() != prefix.lower():
            continue
        if p_num != num:
            _apply_numbered_label(m, p_prefix, num, p_sep, p_tail)
            changed.append(j)
        num += 1
    return changed


def smart_renumber_after_insert(marks: list, inserted: Candidate) -> list:
    """Name a newly inserted cut and ripple subsequent chapter numbers smartly.

    Handles the two things people actually do when editing cuts:
      * Splitting Chapter 1 at 0:00 (when no Prologue exists yet and Chapter 2
        follows) turns 0:00 into Prologue and makes the new cut Chapter 1.
      * Inserting anywhere else numbers the new cut after the preceding
        chapter and shifts following colliding chapters up by 1 (without
        shifting if you were filling a missing gap like 2 -> [new 3] -> 4).
    """
    ordered = sorted(marks, key=lambda m: m.time)
    if inserted not in ordered:
        return []
    idx = ordered.index(inserted)
    changed = [idx]

    # Case 1: splitting Chapter 1 at 0:00 so the opening becomes Prologue
    if idx == 1 and ordered[0].time < 1.0 and not is_intro_division_label(ordered[0].label):
        p0 = parse_chapter_label(ordered[0].label)
        next_p = parse_chapter_label(ordered[2].label) if len(ordered) > 2 else None
        is_ch1 = p0 is not None and p0[1] == 1
        has_gap_for_ch2 = next_p is not None and next_p[1] > 2
        if is_ch1 and not has_gap_for_ch2:
            prefix = p0[0]
            _make_prologue_mark(ordered[0])
            _apply_numbered_label(inserted, prefix, 1)
            changed = [0, 1]
            # If the next chapter was also numbered 1 (rare), ripple it up
            if next_p is not None and next_p[0].lower() == prefix.lower() and next_p[1] <= 1:
                changed.extend(_ripple_numbered_from(ordered, 2, 2, prefix))
            return sorted(set(changed))

    # Case 2: inserting a cut before Chapter 1 (e.g. Chapter 1 was at 1:00 and
    # the user adds a cut at 0:15) -> name it Prologue
    if idx == 0 and len(ordered) >= 2:
        p1 = parse_chapter_label(ordered[1].label)
        if p1 is not None and p1[1] == 1:
            _make_prologue_mark(inserted)
            return [0]

    # Case 3: find the nearest numbered chapter before `idx`
    prev_p = None
    for j in range(idx - 1, -1, -1):
        if _is_part_reset_label(ordered[j].label):
            break
        parsed = parse_chapter_label(ordered[j].label)
        if parsed is not None:
            prev_p = parsed
            break

    if prev_p is not None:
        prefix, prev_num = prev_p[0], prev_p[1]
        new_num = prev_num + 1
    else:
        # No numbered chapter before this cut: match the next numbered chapter's
        # prefix (or default to "Chapter") and start at 1.
        prefix = "Chapter"
        for j in range(idx + 1, len(ordered)):
            parsed = parse_chapter_label(ordered[j].label)
            if parsed is not None:
                prefix = parsed[0]
                break
        new_num = 1

    _apply_numbered_label(inserted, prefix, new_num)

    # Only ripple following chapters up if the next matching chapter would
    # otherwise collide (<= new_num). If the user was filling a gap (e.g.
    # inserting Chapter 3 between Chapter 2 and Chapter 4), leave 4+ alone.
    next_p = None
    for j in range(idx + 1, len(ordered)):
        if _is_part_reset_label(ordered[j].label):
            break
        parsed = parse_chapter_label(ordered[j].label)
        if parsed is not None and parsed[0].lower() == prefix.lower():
            next_p = parsed
            break
    if next_p is not None and next_p[1] <= new_num:
        changed.extend(_ripple_numbered_from(ordered, idx + 1, new_num + 1, prefix))

    return sorted(set(changed))


def smart_renumber_after_rename(marks: list, index: int,
                                old_label: str, new_label: str) -> list:
    """Ripple following chapter numbers when a chapter's role or number changes.

    Examples:
      * Renaming Chapter 1 -> Prologue renumbers Chapter 2, 3, 4 -> 1, 2, 3.
      * Renaming Chapter 2 -> Chapter 1 renumbers Chapter 3, 4 -> 2, 3.
      * Renaming Chapter 3 -> Interlude renumbers Chapter 4, 5 -> 3, 4.
      * Renaming to a free-form title ('Typed By Me') leaves later chapters alone.
    """
    ordered = sorted(marks, key=lambda m: m.time)
    if not (0 <= index < len(ordered)):
        return []
    old_p = parse_chapter_label(old_label)
    new_p = parse_chapter_label(new_label)

    # Case A: renamed to a named division (Prologue, Opening, Interlude...)
    if is_special_division_label(new_label):
        prev_num = 0
        for j in range(index - 1, -1, -1):
            if _is_part_reset_label(ordered[j].label):
                break
            parsed = parse_chapter_label(ordered[j].label)
            if parsed is not None:
                prev_num = parsed[1]
                break
        # Find the prefix used by the numbered chapters after this row
        next_prefix = None
        next_num = None
        for j in range(index + 1, len(ordered)):
            if _is_part_reset_label(ordered[j].label):
                break
            parsed = parse_chapter_label(ordered[j].label)
            if parsed is not None:
                next_prefix, next_num = parsed[0], parsed[1]
                break
        if next_prefix is not None and next_num != prev_num + 1:
            return _ripple_numbered_from(
                ordered, index + 1, prev_num + 1, next_prefix)
        return []

    # Case B: renamed to a numbered chapter with a changed number/prefix
    if new_p is not None:
        new_prefix, new_num = new_p[0], new_p[1]
        old_same = (old_p is not None and old_p[1] == new_num
                    and old_p[0].lower() == new_prefix.lower())
        if not old_same:
            # Update following numbered chapters to count from new_num + 1
            changed = []
            num = new_num + 1
            for j in range(index + 1, len(ordered)):
                m = ordered[j]
                lbl = m.label
                if _is_part_reset_label(lbl):
                    break
                if is_special_division_label(lbl):
                    continue
                parsed = parse_chapter_label(lbl)
                if parsed is None:
                    continue
                p_prefix, p_num, p_sep, p_tail = parsed
                if p_num != num or p_prefix.lower() != new_prefix.lower():
                    _apply_numbered_label(m, new_prefix, num, p_sep, p_tail)
                    changed.append(j)
                num += 1
            return changed
    return []


def smart_renumber_after_delete(marks: list, removed_at: int,
                                removed_labels: list) -> list:
    """Ripple following chapters down when a consecutive numbered chapter is removed."""
    if not removed_labels:
        return []
    ordered = sorted(marks, key=lambda m: m.time)
    last_p = parse_chapter_label(removed_labels[-1])
    if last_p is None:
        return []
    prefix, last_removed_num = last_p[0], last_p[1]
    # Only ripple if the next numbered chapter after the deletion was
    # consecutive with the removed chapter (so deleting a stray misnumbered
    # false alarm like "Chapter 1: of them" between 6 and 7 never alters 7).
    next_p = None
    for j in range(removed_at, len(ordered)):
        if _is_part_reset_label(ordered[j].label):
            break
        parsed = parse_chapter_label(ordered[j].label)
        if parsed is not None and parsed[0].lower() == prefix.lower():
            next_p = parsed
            break
    if next_p is None or next_p[1] != last_removed_num + 1:
        return []
    prev_num = 0
    for j in range(min(removed_at, len(ordered)) - 1, -1, -1):
        if _is_part_reset_label(ordered[j].label):
            break
        parsed = parse_chapter_label(ordered[j].label)
        if parsed is not None and parsed[0].lower() == prefix.lower():
            prev_num = parsed[1]
            break
    return _ripple_numbered_from(ordered, removed_at, prev_num + 1, prefix)


def bulk_rename_marks(marks: list, pattern: str, start: int = 1,
                      keep_special: bool = True,
                      keep_subtitles: bool = False) -> list:
    """Rename every chapter in `marks` using a pattern like 'Chapter #'.

    `#` is replaced with the running number (1, 2, 3...); repeated `#` pads
    with leading zeros (`##` -> 01, 02...). If the pattern has no `#`, ' #' is
    appended automatically so typing 'Chapter' works the same as 'Chapter #'.
    When `keep_special` is True, named divisions (Prologue, Epilogue,
    Interlude...) keep their own names and do not consume a chapter number.
    """
    template = (pattern or "").strip() or "Chapter #"
    if "#" not in template:
        template = f"{template} #"
    ordered = sorted(marks, key=lambda m: m.time)
    num = max(0, int(start))
    labels = []
    for mark in ordered:
        current = mark.label
        if keep_special and is_special_division_label(current):
            labels.append(current)
            continue
        formatted = re.sub(
            r"#+", lambda m, n=num: str(n).zfill(len(m.group(0))), template
        )
        if keep_subtitles:
            parsed = parse_chapter_label(current)
            if parsed and parsed[3]:
                formatted = f"{formatted}{parsed[2] or ': '}{parsed[3]}"
        mark.kind = "custom"
        mark.named = True
        mark.number = num
        mark.title = formatted
        mark.label_override = ""
        mark.user_named = True
        mark.by_hand = False
        mark.from_file = False
        labels.append(mark.label)
        num += 1
    return labels
