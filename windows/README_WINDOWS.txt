Audiobook Toolkit (Windows)
===========================

Converts Audible .aax and .aaxc audiobooks into .m4b or builds audiobooks out
of loose .mp3 files, keeping chapters and cover art. It can also stitch
multi-part downloads into a single book.


What you need
-------------
  * Windows 10 or Windows 11 (64-bit).

Nothing else. There is no command prompt step and nothing else to install:
the tools that do the converting (ffmpeg, ffprobe, AtomicParsley, MP4Box,
and whisper-cli) are bundled right inside the app.


Installing and opening it
-------------------------
1. Double-click "Audiobook Toolkit Setup.exe".

   The FIRST time, Windows Defender SmartScreen may show a blue screen saying
   "Windows protected your PC". This is expected -- the installer is not signed
   with a paid Microsoft developer certificate. To run it anyway:

       Click "More info"  ->  Click "Run anyway"

2. Follow the setup wizard (it installs for your Windows account and does not
   require an administrator password).

3. Open Audiobook Toolkit from your Start Menu or Desktop shortcut.


Using it
--------
Drop files anywhere in the dashed box. The whole box is the target and tints
in the accent colour when you are over it.

The swatch at the top right changes the colour theme -- seven to choose from.

  Batch AAX Converter   .aax and .aaxc -> .m4b, lossless, chapters and artwork
                        kept. "Convert & Combine" joins multi-part downloads
                        into one audiobook. .aaxc files automatically use a
                        matching .voucher file sitting beside them.

  MP3 -> M4B            Turns loose .mp3 files into a real audiobook.
                        "Build M4B Audiobook" makes one book with a chapter
                        per file.

  Merge Audiobooks      Joins parts you already converted, or updates title,
                        author and cover art on a single .m4b losslessly via
                        "Save Tags & Cover".

  Advanced Editor       For .mp3 or .m4b files whose chapters are in the wrong
                        places -- several chapters inside one file, or a
                        chapter that runs across two files. It listens to
                        the audio to find where each chapter starts, lets you
                        adjust cuts on the waveform, and either splits .mp3
                        files losslessly for MP3 -> M4B or writes chapters
                        straight into an .m4b losslessly via
                        "Apply Chapters to M4B".

                        The first time you use "Find Chapters" it offers to
                        download the listening model (about 148 MB). That
                        happens once and is kept inside the app's folder.
                        Everything runs on your own PC -- no audio is
                        uploaded anywhere.

Finished files are saved in a folder called "Audiobook-converter" on your
Desktop, which the app creates on first launch. Under "SAVE TO" in the sidebar,
"Browse..." picks somewhere else -- an external drive, for example. The choice
is remembered.

Select a queued file and the sidebar lets you edit its title, its author and
its cover art before converting. Hover the artwork to change it. Each field has
a small mark to its left that unlocks it, and turns into a revert arrow while
you are editing, so nothing is changed by accident.


Activation bytes
----------------
Decrypting .aax files needs the 8-character activation bytes for your own
Audible account. (For .aaxc files, drop the file with its matching .voucher
file in the same folder instead -- no activation bytes needed.)

Click the mark beside "ACTIVATION BYTES" at the top of the
Batch AAX Converter tab to enter yours, then click Save. They are stored
locally in .settings.json and remembered from then on.

Only convert audiobooks you actually own.


If something goes wrong
-----------------------
Every run is logged in:

    Desktop\Audiobook-converter\.logs\

The status log -- the dot at the top right, beside the colour swatch -- shows
the exact commands used, so a failure usually explains itself. The dot stays
green while everything is working, turns yellow at a warning and red at a
failure.
