"""Lightweight offline TTS with eSpeak NG (https://github.com/espeak-ng/espeak-ng).

Classic formant synthesis: no model to load, so it costs a few MB of RAM
for the moment a message is spoken and nothing while idle. Meant for
machines with little memory, and for Linux, where Windows SAPI does not
exist. Optional: everything degrades to ``available() == False`` when the
``espeak-ng`` (or older ``espeak``) program is not installed.

eSpeak NG runs as a separate program (GPL-3.0); this module only calls it,
so nothing GPL is linked into the app. The Windows exe downloads a copy of
the program and its data as the "espeak" pack (see packs.py) when the user
picks it, so it works there without installing eSpeak NG.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading

DEFAULT_VOICE = "en-us"
DEFAULT_RATE = 175  # words per minute, eSpeak NG's own default

# Voice names are language codes ("en-us", "pt-br") with an optional
# "+variant" ("en-us+f3"). Never let one start with "-": it would read as an
# option. Text goes in on stdin, never on the command line.
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]*(\+[A-Za-z0-9_\-]+)?$")

# Windows installer puts the program here, usually not on PATH.
_WINDOWS_PATHS = (
    r"C:\Program Files\eSpeak NG\espeak-ng.exe",
    r"C:\Program Files (x86)\eSpeak NG\espeak-ng.exe",
)



def _bundled_dir() -> str | None:
    """The copy of eSpeak NG the Windows exe downloaded (or, in older
    builds, carried inside the exe), if any."""
    if os.name != "nt":
        return None
    import packs

    downloaded = packs.program_dir("espeak")
    if downloaded and (downloaded / "espeak-ng.exe").is_file():
        return str(downloaded)
    roots = [getattr(sys, "_MEIPASS", None), os.path.dirname(os.path.abspath(sys.executable))]
    for root in roots:
        if root and os.path.isfile(os.path.join(root, "espeak-ng", "espeak-ng.exe")):
            return os.path.join(root, "espeak-ng")
    return None


_voices_cache: list[dict] | None = None
_voices_lock = threading.Lock()


def executable() -> str | None:
    """Path of the eSpeak NG program, or None when it is not installed."""
    override = os.environ.get("TWITCHTTS_ESPEAK")
    if override:
        return override if os.path.isfile(override) else None
    for name in ("espeak-ng", "espeak"):
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        for path in _WINDOWS_PATHS:
            if os.path.isfile(path):
                return path
        bundled = _bundled_dir()
        if bundled:
            return os.path.join(bundled, "espeak-ng.exe")
    return None


def _command(exe: str) -> list[str]:
    """``exe`` plus the data path when it is the bundled copy.

    An installed eSpeak NG finds its data through the registry; the bundled
    one has no registry entry, so point it at the folder next to it.
    """
    folder = os.path.dirname(exe)
    if os.path.isdir(os.path.join(folder, "espeak-ng-data")) and folder == _bundled_dir():
        return [exe, f"--path={folder}"]
    return [exe]


def available() -> bool:
    return executable() is not None


def _no_window_flags() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def parse_voices(listing: str) -> list[dict]:
    """Turn ``espeak-ng --voices`` output into the app's voice list format.

    Skips MBROLA voices (they need separate, non-free voice data) and
    variants, and keeps one entry per language code.
    """
    voices: list[dict] = []
    seen: set[str] = set()
    for line in listing.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 5:
            continue
        code, age_gender, title, path = fields[1], fields[2], fields[3], fields[4]
        if code == "variant" or path.startswith(("mb/", "mb\\")) or code in seen:
            continue
        if not _VOICE_RE.match(code):
            continue
        seen.add(code)
        gender = {"M": "Male", "F": "Female"}.get(age_gender.rpartition("/")[2], "")
        title = title.replace("_", " ")
        voices.append(
            {
                "name": code,
                "gender": gender,
                "locale": code,
                "label": f"{title} ({code})",
            }
        )
    voices.sort(key=lambda v: v["label"].lower())
    return voices


def list_voices() -> list[dict]:
    """Installed eSpeak NG voices (cached after the first call)."""
    global _voices_cache
    with _voices_lock:
        if _voices_cache is not None:
            return _voices_cache
    exe = executable()
    if exe is None:
        return []
    out = subprocess.run(
        _command(exe) + ["--voices"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=_no_window_flags(),
    ).stdout
    voices = parse_voices(out)
    with _voices_lock:
        _voices_cache = voices
    return voices


def valid_voice(name: str | None) -> bool:
    return bool(name) and bool(_VOICE_RE.match(name))


def resolve(voice: str | None, preferred: str = DEFAULT_VOICE) -> str:
    """The eSpeak voice to use: ``voice`` if it is one, else ``preferred``.

    Other engines' names (an edge-tts or Piper voice) never reach eSpeak.
    """
    for name in (voice, preferred):
        if not valid_voice(name):
            continue
        base = name.split("+", 1)[0].lower()
        try:
            known = {v["name"].lower() for v in list_voices()}
        except Exception:  # noqa: BLE001 - listing failed, trust the name
            known = set()
        if not known or base in known:
            return name
    return DEFAULT_VOICE


def synthesize(text: str, voice: str = DEFAULT_VOICE, rate: int = DEFAULT_RATE) -> bytes:
    """Speak ``text`` with eSpeak NG and return WAV bytes."""
    exe = executable()
    if exe is None:
        raise RuntimeError("eSpeak NG is not installed")
    if not valid_voice(voice):
        voice = DEFAULT_VOICE
    rate = max(80, min(450, int(rate)))
    proc = subprocess.run(
        # -b 1: stdin is UTF-8. --stdout: write a WAV file to stdout.
        _command(exe) + ["--stdout", "-b", "1", "-v", voice, "-s", str(rate)],
        input=text.encode("utf-8"),
        capture_output=True,
        timeout=30,
        creationflags=_no_window_flags(),
    )
    audio = proc.stdout
    if proc.returncode != 0 or not audio.startswith(b"RIFF"):
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(err or "eSpeak NG synthesis failed")
    return fix_wav_sizes(audio)


def fix_wav_sizes(audio: bytes) -> bytes:
    """Write the real sizes into a WAV header eSpeak streamed to a pipe.

    Writing to a pipe it cannot seek, eSpeak leaves the RIFF and data sizes
    at about 2 GB; some decoders then read past the end or refuse the file.
    """
    pos = audio.find(b"data", 12)
    if pos < 0 or len(audio) < pos + 8:
        return audio
    fixed = bytearray(audio)
    fixed[4:8] = (len(audio) - 8).to_bytes(4, "little")
    fixed[pos + 4 : pos + 8] = (len(audio) - pos - 8).to_bytes(4, "little")
    return bytes(fixed)
