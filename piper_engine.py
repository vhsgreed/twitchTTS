"""Offline neural TTS with Piper (https://github.com/OHF-Voice/piper1-gpl).

Optional engine: everything here degrades to ``available() == False`` when
the ``piper-tts`` package is not installed. Voice models (``*.onnx`` plus
``*.onnx.json``) live in ``piper-voices`` next to ``config.json`` and are
downloaded from the rhasspy/piper-voices repository on Hugging Face on
first use.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

from config import get_config_dir
from memtrim import trim_heap

# CC0-licensed voice (OHF voice-datasets), safe for monetized streams.
DEFAULT_VOICE = "en_US-joe-medium"

_URL = (
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
    "{family}/{code}/{name}/{quality}/{code}-{name}-{quality}{ext}?download=true"
)
_VOICE_RE = re.compile(
    r"^(?P<family>[a-z]{2,3})_(?P<region>[A-Z]{2})-(?P<name>[A-Za-z0-9_]+)-"
    r"(?P<quality>x_low|low|medium|high)$"
)

# The list of every published voice, with sizes (rhasspy/piper-voices).
_CATALOG_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/voices.json?download=true"
CATALOG_MAX_AGE = 24 * 3600  # refetch the list at most once a day
QUALITIES = ("x_low", "low", "medium", "high")  # smallest model first
_catalog_lock = threading.Lock()

_loaded: dict[str, object] = {}  # insertion order = least recently used first
# Each loaded voice holds 60-120 MB, so only the voice in use is kept. A
# viewer's !voice override with another Piper voice swaps the model, which
# costs a load (about a second) instead of a second model in memory.
MAX_LOADED_VOICES = 1
# onnxruntime starts one worker thread per CPU core by default (16+ on a
# desktop) and keeps them spinning after each run. Two threads keep a chat
# line well under a second; more mostly add threads and memory.
INFERENCE_THREADS = max(1, min(2, os.cpu_count() or 1))
_load_lock = threading.Lock()
_synth_lock = threading.Lock()  # espeak phonemizer state is process-global
_download_lock = threading.Lock()


def available() -> bool:
    """True when the piper-tts package can be imported."""
    try:
        return importlib.util.find_spec("piper_tts") is not None
    except (ImportError, ValueError):
        return False


def voices_dir() -> Path:
    return Path(get_config_dir()) / "piper-voices"


def installed_voices() -> list[str]:
    folder = voices_dir()
    if not folder.is_dir():
        return []
    return sorted(
        p.name[: -len(".onnx")]
        for p in folder.glob("*.onnx")
        if p.with_name(p.name + ".json").is_file()
    )


def list_voices() -> list[dict]:
    """Installed voices in the engine's browser-facing format."""
    result = []
    for name in installed_voices():
        locale = name.split("-", 1)[0].replace("_", "-")
        try:
            with open(voices_dir() / f"{name}.onnx.json", encoding="utf-8") as f:
                code = json.load(f).get("language", {}).get("code")
            if code:
                locale = str(code).replace("_", "-")
        except (OSError, ValueError):
            pass
        result.append(
            {"name": name, "gender": "", "locale": locale, "label": f"{name} (Piper, {locale})"}
        )
    return result


def resolve(voice: str | None, preferred: str = DEFAULT_VOICE) -> str | None:
    """An installed voice: ``voice`` if installed, else ``preferred``, else any."""
    installed = installed_voices()
    for candidate in (voice, preferred):
        if candidate and candidate in installed:
            return candidate
    return installed[0] if installed else None


# Piper needs extra language data (the "piper-languages" pack in the
# Windows exe) for these: Arabic diacritics, Hebrew niqqud, Lithuanian stress.
LANGUAGE_PACK_FAMILIES = ("ar", "he", "lt")
LANGUAGE_PACK = "piper-languages"


def needs_language_pack(name: str) -> bool:
    return str(name).split("_", 1)[0] in LANGUAGE_PACK_FAMILIES


def parse_catalog(data: dict, installed: set[str] | None = None) -> list[dict]:
    """voices.json from piper-voices to a list of downloadable voices.

    Each entry: name, locale (en-US), language (English), quality, size_mb
    (the .onnx model), installed and a label. Names that ``ensure_voice``
    cannot fetch are skipped. Sorted by quality (smallest first), then name.
    """
    installed = installed or set()
    voices = []
    for key, info in (data or {}).items():
        if not isinstance(info, dict) or not _VOICE_RE.match(str(key)):
            continue
        quality = str(info.get("quality") or _VOICE_RE.match(key).group("quality"))
        if quality not in QUALITIES:
            continue
        size = 0
        for path, meta in (info.get("files") or {}).items():
            if str(path).endswith(".onnx") and isinstance(meta, dict):
                size = int(meta.get("size_bytes") or 0)
        size_mb = round(size / 1e6) if size else None
        locale = key.split("-", 1)[0].replace("_", "-")
        lang = info.get("language") if isinstance(info.get("language"), dict) else {}
        language = str(lang.get("name_english") or locale)
        country = lang.get("country_english")
        if country:
            language = f"{language} ({country})"
        mark = " (installed)" if key in installed else ""
        size_text = f", {size_mb} MB" if size_mb else ""
        voices.append(
            {
                "name": key,
                "locale": locale,
                "language": language,
                "quality": quality,
                "size_mb": size_mb,
                "installed": key in installed,
                "label": f"{key}{size_text}{mark}",
            }
        )
    voices.sort(key=lambda v: (QUALITIES.index(v["quality"]), v["name"].lower()))
    return voices


def catalog(log=None) -> list[dict]:
    """Every published Piper voice (see ``parse_catalog``).

    The list (~1 MB) is cached in the voices folder and fetched again at
    most once a day. Offline, the cached copy is used; without one, only
    the installed voices are listed.
    """
    path = voices_dir() / "voices.json"
    with _catalog_lock:
        fresh = path.is_file() and time.time() - path.stat().st_mtime < CATALOG_MAX_AGE
        if not fresh:
            try:
                req = urllib.request.Request(_CATALOG_URL, headers={"User-Agent": "twitchTTS"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    body = resp.read()
                json.loads(body)  # only cache a list that parses
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name("voices.json.part")
                tmp.write_bytes(body)
                os.replace(tmp, path)
            except Exception as exc:  # noqa: BLE001 - offline: use what we have
                if log:
                    log(f"Could not fetch the Piper voice list: {exc}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    installed = set(installed_voices())
    voices = parse_catalog(data, installed)
    listed = {v["name"] for v in voices}
    # Installed voices missing from the list (offline, first run) still show.
    for name in sorted(installed - listed):
        match = _VOICE_RE.match(name)
        quality = match.group("quality") if match else "medium"
        voices.append(
            {"name": name, "locale": name.split("-", 1)[0].replace("_", "-"),
             "language": name.split("-", 1)[0].replace("_", "-"), "quality": quality, "size_mb": None, "installed": True,
             "label": f"{name} (installed)"}
        )
    return voices


def _cached_catalog() -> dict:
    try:
        data = json.loads((voices_dir() / "voices.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def expected_files(name: str, data: dict | None = None) -> dict[str, dict]:
    """Size and MD5 of a voice's files from the catalog, by extension.

    ``{".onnx": {"size_bytes": .., "md5_digest": ..}, ".onnx.json": {..}}``;
    empty when the catalog does not list the voice.
    """
    info = (data if data is not None else _cached_catalog()).get(name)
    result: dict[str, dict] = {}
    if not isinstance(info, dict):
        return result
    for path, meta in (info.get("files") or {}).items():
        if not isinstance(meta, dict):
            continue
        for ext in (".onnx.json", ".onnx"):
            if str(path).endswith(ext):
                result[ext] = meta
                break
    return result


class ChecksumError(RuntimeError):
    """A downloaded voice file does not match the catalog."""


def _fetch_checked(url: str, dest: Path, meta: dict | None, progress=None) -> None:
    """Download ``url`` to ``dest`` via a .part file, checking size and MD5."""
    tmp = dest.with_name(dest.name + ".part")
    digest = hashlib.md5(usedforsecurity=False)
    size = int((meta or {}).get("size_bytes") or 0)
    done = 0
    req = urllib.request.Request(url, headers={"User-Agent": "twitchTTS"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
            total = size or int(resp.headers.get("Content-Length") or 0)
            while chunk := resp.read(1 << 20):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if size and done != size:
            raise ChecksumError(f"{dest.name}: got {done} bytes, expected {size}")
        md5 = str((meta or {}).get("md5_digest") or "").lower()
        if md5 and digest.hexdigest() != md5:
            raise ChecksumError(f"{dest.name}: checksum mismatch, download discarded")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def ensure_voice(name: str = DEFAULT_VOICE, log=None, progress=None) -> bool:
    """Download a voice if it is missing. Returns True when it is installed.

    Each file is checked against the size and MD5 that the piper-voices
    catalog lists for it, and kept only when both match. ``progress(done,
    total)`` follows the model download.
    """
    match = _VOICE_RE.match(name or "")
    if not match:
        raise ValueError(f"Not a Piper voice name: {name!r} (like en_US-joe-medium)")
    with _download_lock:
        if name in installed_voices():
            return True
        folder = voices_dir()
        folder.mkdir(parents=True, exist_ok=True)
        family = match.group("family")
        args = {
            "family": family,
            "code": f"{family}_{match.group('region')}",
            "name": match.group("name"),
            "quality": match.group("quality"),
        }
        expected = expected_files(name)
        if not expected:
            catalog(log=log)  # first run, or a voice newer than the cached list
            expected = expected_files(name)
        if not expected and log:
            log(f"Piper voice {name} is not in the voice list; downloading it unchecked.")
        if log:
            log(f"Downloading Piper voice {name}...")
        # Config first, model last: a voice counts as installed only once
        # both files exist, and each lands via an atomic rename.
        for ext in (".onnx.json", ".onnx"):
            dest = folder / f"{name}{ext}"
            url = _URL.format(ext=ext, **args)
            try:
                _fetch_checked(url, dest, expected.get(ext), progress if ext == ".onnx" else None)
            except ChecksumError:
                # The cached list may predate a re-upload: refresh it, retry once.
                fresh = _refetch_catalog(log)
                meta = expected_files(name, fresh).get(ext)
                if not meta or meta == expected.get(ext):
                    raise
                _fetch_checked(url, dest, meta, progress if ext == ".onnx" else None)
        if log:
            log(f"Piper voice {name} installed in {folder}")
        return True


def _refetch_catalog(log=None) -> dict:
    path = voices_dir() / "voices.json"
    try:
        os.utime(path, (0, 0))  # mark stale so catalog() fetches it again
    except OSError:
        pass
    catalog(log=log)
    return _cached_catalog()


def remove_voice(name: str) -> None:
    """Delete an installed voice's files."""
    if not _VOICE_RE.match(name or ""):
        raise ValueError(f"Not a Piper voice name: {name!r}")
    with _download_lock:
        if name in loaded_voices():
            unload_all()
        for ext in (".onnx", ".onnx.json"):
            (voices_dir() / f"{name}{ext}").unlink(missing_ok=True)


def _load_lean(model_path: str):
    """Load a voice with onnxruntime's CPU memory arena off.

    ``PiperVoice.load`` uses default session options, and the arena keeps the
    peak buffer of every message length it has seen: RSS grew from ~140 MB to
    ~700 MB over 40 chat-sized messages on geekom. Without the arena it levels
    off around 300 MB for about 40 ms more per message.
    """
    import onnxruntime
    from piper_tts import PiperVoice
    from piper_tts.config import PiperConfig

    with open(f"{model_path}.json", encoding="utf-8") as f:
        config = PiperConfig.from_dict(json.load(f))
    opts = onnxruntime.SessionOptions()
    opts.enable_cpu_mem_arena = False
    opts.intra_op_num_threads = INFERENCE_THREADS
    opts.inter_op_num_threads = 1
    # Idle worker threads sleep instead of spinning on a CPU core.
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = onnxruntime.InferenceSession(
        model_path, sess_options=opts, providers=["CPUExecutionProvider"]
    )
    return PiperVoice(config=config, session=session)


def _voice(name: str):
    with _load_lock:
        voice = _loaded.pop(name, None)
        if voice is None:
            path = str(voices_dir() / f"{name}.onnx")
            try:
                voice = _load_lean(path)
            except Exception:
                # piper-tts API drift: fall back to the stock loader.
                from piper_tts import PiperVoice

                voice = PiperVoice.load(path)
        _loaded[name] = voice  # (re)insert as most recently used
        while len(_loaded) > MAX_LOADED_VOICES:
            _loaded.pop(next(iter(_loaded)))
            trim_heap()
        return voice


def _synthesize_here(text: str, voice: str) -> bytes:
    """Synthesize in this process (the worker process, or tests)."""
    model = _voice(voice)
    buf = io.BytesIO()
    with _synth_lock, wave.open(buf, "wb") as wav:
        model.synthesize_wav(text, wav)
    trim_heap()
    data = buf.getvalue()
    if len(data) <= 44:
        raise RuntimeError("Piper produced no audio")
    return data


# ---------------------------------------------------------------------------
# Piper runs in a helper process. onnxruntime and piper-tts stay in memory
# once imported (45-70 MB even with no model loaded), so the only way to give
# all of it back when another engine takes over is to end the process. A
# crash or hang in the helper also cannot take the engine down: the request
# fails, the fallback engine speaks, and the next request starts a new helper.
# ---------------------------------------------------------------------------
USE_WORKER_PROCESS = True
LOAD_TIMEOUT = 180.0  # first load reads a 60-120 MB model from disk
SPEAK_TIMEOUT = 60.0


def _worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--piper-worker"]
    return [sys.executable, os.path.abspath(__file__)]


class _Worker:
    """The helper process, one request at a time over stdin/stdout."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.voice: str | None = None
        self.lock = threading.Lock()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _start(self) -> None:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            _worker_command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(os.environ, TWITCHTTS_PIPER_WORKER="1"),
            creationflags=flags,
        )
        self.voice = None

    def _kill(self) -> None:
        proc, self.proc, self.voice = self.proc, None, None
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - already gone
            pass
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except Exception:  # noqa: BLE001
                pass

    def call(self, request: dict, timeout: float) -> bytes:
        with self.lock:
            if not self.alive():
                self._kill()
                self._start()
            proc = self.proc
            # A hung helper is killed, which ends the read below with EOF.
            watchdog = threading.Timer(timeout, proc.kill)
            watchdog.daemon = True
            watchdog.start()
            try:
                proc.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline()
                if not header:
                    raise RuntimeError("Piper helper stopped")
                reply = json.loads(header)
                size = int(reply.get("size", 0)) if reply.get("ok") else 0
                data = proc.stdout.read(size) if size else b""
                if len(data) != size:
                    raise RuntimeError("Piper helper stopped mid-reply")
            except (OSError, ValueError, RuntimeError) as exc:
                timed_out = not watchdog.is_alive()
                self._kill()
                if timed_out:
                    raise RuntimeError(f"Piper helper did not answer within {int(timeout)} s") from None
                raise RuntimeError(f"Piper helper failed: {exc}") from None
            finally:
                watchdog.cancel()
            if not reply.get("ok"):
                raise RuntimeError(str(reply.get("error") or "Piper failed"))
            self.voice = request.get("voice") or self.voice
            return data

    def stop(self) -> None:
        with self.lock:
            proc = self.proc
            if proc is None:
                return
            try:
                proc.stdin.close()  # the helper exits on end of input
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - fall through to kill
                pass
            self._kill()


_worker = _Worker()


def loaded_voices() -> list[str]:
    if USE_WORKER_PROCESS:
        return [_worker.voice] if _worker.alive() and _worker.voice else []
    return list(_loaded)


def unload_all() -> None:
    """Give all of Piper's memory back: end the helper process."""
    if USE_WORKER_PROCESS:
        _worker.stop()
        return
    with _load_lock:
        if not _loaded:
            return
        _loaded.clear()
    trim_heap()


def preload(name: str) -> None:
    if USE_WORKER_PROCESS:
        _worker.call({"op": "load", "voice": name}, LOAD_TIMEOUT)
        return
    _voice(name)


def synthesize(text: str, voice: str) -> bytes:
    """Synthesize ``text`` with an installed voice and return WAV bytes."""
    if not USE_WORKER_PROCESS:
        return _synthesize_here(text, voice)
    timeout = SPEAK_TIMEOUT if voice in loaded_voices() else LOAD_TIMEOUT
    data = _worker.call({"op": "speak", "voice": voice, "text": text}, timeout)
    if len(data) <= 44:
        raise RuntimeError("Piper produced no audio")
    return data


def worker_main() -> None:
    """Run as the Piper helper: answer requests on stdin until it closes."""
    from memtrim import set_process_name

    set_process_name("twitchtts-piper")
    # Replies go to the original stdout; anything a library prints goes to
    # stderr instead of corrupting them.
    # File descriptors, not sys.stdin/sys.stdout: a windowed (no console)
    # exe may leave those as None even though the pipes are there.
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    stdin = os.fdopen(0, "rb", closefd=False)
    while True:
        line = stdin.readline()
        if not line:
            return
        data = b""
        try:
            request = json.loads(line)
            if request.get("op") == "load":
                _voice(str(request["voice"]))
            elif request.get("op") == "speak":
                data = _synthesize_here(str(request["text"]), str(request["voice"]))
            else:
                raise ValueError(f"unknown request {request.get('op')!r}")
            header = {"ok": True, "size": len(data)}
        except Exception as exc:  # noqa: BLE001 - report it, keep serving
            header, data = {"ok": False, "error": str(exc) or type(exc).__name__}, b""
        out.write(json.dumps(header).encode("utf-8") + b"\n" + data)
        out.flush()


if __name__ == "__main__":
    worker_main()
