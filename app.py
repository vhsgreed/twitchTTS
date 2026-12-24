"""Run the Twitch chat listener, TTS API, and browser event stream.

The process has three cooperating pieces:

* an asyncio task that reads anonymous Twitch IRC messages;
* a small HTTP server that serves the web UI and synthesizes audio; and
* an asyncio SSE server that sends logs, voices, and accepted chat messages
    to connected browser clients.

Runtime settings are loaded from ``config.json`` next to this file.
"""

import argparse
import asyncio
import base64
import concurrent.futures
import http.server
import json
import os
import queue
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from pathlib import Path


import announce
import azure_engine
import espeak_engine
import kitten_engine
import packs
import piper_engine
import pocket_engine
import sapi_engine
import power_events
import twitch_events
from config import get_config_dir, get_config_path, load_config, save_config
from emotes import fetch_emote_names
from sanitize import sanitize_chat_text

try:
    from audio import AudioPlayer, init_player

    AUDIO_IMPORT_OK = True
    AUDIO_IMPORT_ERROR = ""
except ImportError as _audio_import_exc:
    # pygame/miniaudio not available: host audio stays disabled, browser mode still works.
    AudioPlayer = None  # type: ignore[assignment]
    init_player = None  # type: ignore[assignment]
    AUDIO_IMPORT_OK = False
    AUDIO_IMPORT_ERROR = str(_audio_import_exc)

LOG_BUFFER_SIZE = 50

# Application base directory: next to the executable when frozen (PyInstaller),
# next to this file when running from source. Bundled data files (web UI,
# example config) live in the onefile extraction dir (_MEIPASS) when frozen.
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
else:
    BASE_DIR = Path(__file__).resolve().parent
    BUNDLE_DIR = BASE_DIR

# Lightweight runtime status for the standalone shell's tray icon.
ENGINE_STATUS = {
    "started_at": time.time(),
    "irc_connected": False,
    "ever_connected": False,
    "last_error": None,
    "last_error_at": 0.0,
}

connected_clients: set[asyncio.StreamWriter] = set()
log_buffer: deque[dict] = deque(maxlen=LOG_BUFFER_SIZE)
log_lock = threading.Lock()
main_loop: asyncio.AbstractEventLoop | None = None
cached_voices: list[dict] | None = None
voices_lock = threading.Lock()
third_party_emotes: set[str] = set()
tts_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="tts")

# Host-audio (server-side playback) state.
server_voice: str = "en-US-JennyNeural"
# Quoted: AudioPlayer is None when the audio import failed.
audio_player: "AudioPlayer | None" = None
speech_queue: queue.Queue | None = None
audio_enabled = False
audio_state = {"muted": False, "volume": 0.8}
last_speak_time: dict[str, float] = {}
last_speak_lock = threading.Lock()

# Set while the engine runs, so shutdown() can stop them. The desktop app
# runs the engine in a thread of its own process and restarts it in place.
http_server: socketserver.TCPServer | None = None
resume_watcher: "power_events.ResumeWatcher | None" = None


CONFIG = load_config()
TWITCH_CHANNEL = CONFIG["twitch_channel"]
HTTP_PORT = CONFIG["http_port"]
STREAM_PORT = CONFIG["stream_port"]
DEFAULT_TTS_VOICE = CONFIG.get("tts_voice", "en-US-JennyNeural")
COMMAND_PREFIX = CONFIG.get("command_prefix", "!tts")
REQUIRE_PREFIX = bool(CONFIG.get("require_prefix", True))
SPECIAL_USERS = {user.lower() for user in CONFIG.get("special_users", [])}
COOLDOWN_SECONDS = float(CONFIG.get("cooldown_seconds", 0))
MAX_CHARS = int(CONFIG.get("max_chars", 200))
AUDIO_CONFIG = CONFIG.get("audio", {}) if isinstance(CONFIG.get("audio", {}), dict) else {}
AUDIO_ENABLED_BY_DEFAULT = bool(AUDIO_CONFIG.get("enabled", True))
QUEUE_SIZE = max(1, int(AUDIO_CONFIG.get("queue_size", 50)))
audio_state["muted"] = bool(AUDIO_CONFIG.get("muted", False))
audio_state["volume"] = max(0.0, min(1.0, float(AUDIO_CONFIG.get("volume", 0.8))))
server_voice = DEFAULT_TTS_VOICE
# The browser page (index.html) is off unless asked for: the tray app talks
# to the API directly and does not need it. It is still served when host
# audio is unavailable, because the page is then the only way to hear chat.
WEB_UI_ENABLED = bool(CONFIG.get("web_ui", False))

# Chat reading: join announcements and speaker names (see announce.py).
speakers = announce.SpeakerTracker()


def apply_chat_reading(cfg: dict) -> None:
    speakers.configure(
        announce=bool(cfg.get("announce_first_chatters", True)),
        announce_template=cfg.get("announce_template", announce.DEFAULT_ANNOUNCE_TEMPLATE),
        speak_names=cfg.get("speak_names", "auto"),
        speak_names_template=cfg.get("speak_names_template", announce.DEFAULT_SPEAK_NAMES_TEMPLATE),
        multi_window=cfg.get("multi_chatter_window_seconds", announce.DEFAULT_MULTI_WINDOW),
    )


apply_chat_reading(CONFIG)

# Twitch alerts (follows, subs, bits, raids, redeems) over EventSub. Off
# until the streamer turns it on and signs in; see twitch_events.py.
twitch_alerts = twitch_events.TwitchEvents(
    store=twitch_events.TokenStore(os.path.join(get_config_dir(), "twitch_auth.json")),
    on_alert=lambda alert: on_twitch_alert(alert),
    log=lambda message, level="info": app_log(message, level=level),
    client_id=str(CONFIG.get("twitch_client_id") or ""),
    settings=CONFIG.get("twitch_events"),
)

# TTS engine mode: "piper" (offline neural, needs the piper-tts package),
# "system" (Windows SAPI, offline), "espeak" (eSpeak NG, offline, classic
# low-RAM voice for Linux and small machines) or "edge" (cloud neural).
# Local engines come first: this is also the fallback order.
FALLBACK_MODES = ("piper", "system", "espeak", "edge")
# Speak only when picked, never as a fallback: "kitten" and "pocket"
# (offline neural, a model download) and "azure" (the user's own quota).
TTS_MODES = (*FALLBACK_MODES, "kitten", "pocket", "azure")
ENGINE_NAMES = {
    "kitten": "Kitten",
    "pocket": "Pocket",
    "azure": "Azure Speech",
    "edge": "edge-tts",
    "piper": "Piper",
    "system": "Windows SAPI",
    "espeak": "eSpeak NG",
}


# Offline engines whose models come from Hugging Face when first picked.
MODEL_ENGINES = {"kitten": kitten_engine, "pocket": pocket_engine}


def mode_unsupported(mode: str) -> str | None:
    """Why ``mode`` cannot run on this machine, or None when it can."""
    if mode not in TTS_MODES:
        return f"Unknown TTS mode: {mode}"
    if mode == "system" and os.name != "nt":
        return "System TTS mode is Windows-only"
    if mode == "piper" and not piper_engine.available():
        if packs.get("piper"):
            return "Piper is not downloaded (Options > Downloads)"
        return "Piper TTS is not installed (pip install piper-tts)"
    if mode == "espeak" and not espeak_engine.available():
        if packs.get("espeak"):
            return "eSpeak NG is not downloaded (Options > Downloads)"
        return "eSpeak NG is not installed (sudo apt install espeak-ng)"
    if mode in MODEL_ENGINES and not MODEL_ENGINES[mode].available():
        # They run on the libraries that come with Piper.
        if packs.get("piper"):
            return f"{ENGINE_NAMES[mode]} needs the Piper engine (Options > Downloads)"
        return f"{ENGINE_NAMES[mode]} needs piper-tts (pip install piper-tts)"
    if mode == "azure" and not azure_engine.configured():
        return "Azure Speech needs a key and region (Options > Voice)"
    return None


# New configs start on Piper (config.example.json); a config from before
# tts_mode existed keeps edge, so an update never changes the voice.
TTS_MODE = str(CONFIG.get("tts_mode", "edge")).lower()
if mode_unsupported(TTS_MODE):
    _usable = next(m for m in FALLBACK_MODES if mode_unsupported(m) is None)
    print(
        f"[{datetime.now().strftime('%H:%M:%S')}] "
        f"{mode_unsupported(TTS_MODE)}; using {ENGINE_NAMES[_usable]}",
        flush=True,
    )
    TTS_MODE = _usable
# When the active engine fails, try the other available engines in
# TTS_MODES order (Piper -> SAPI -> eSpeak -> edge) instead of dropping the message.
TTS_FALLBACK = bool(CONFIG.get("tts_fallback", True))
PIPER_VOICE = str(CONFIG.get("piper_voice") or piper_engine.DEFAULT_VOICE)
# SAPI voice name; empty means the Windows default voice.
SYSTEM_VOICE = str(CONFIG.get("system_voice") or "")
ESPEAK_VOICE = str(CONFIG.get("espeak_voice") or espeak_engine.DEFAULT_VOICE)
KITTEN_VOICE = str(CONFIG.get("kitten_voice") or kitten_engine.DEFAULT_VOICE)
POCKET_VOICE = str(CONFIG.get("pocket_voice") or pocket_engine.DEFAULT_VOICE)
AZURE_VOICE = str(CONFIG.get("azure_voice") or azure_engine.DEFAULT_VOICE)


def _espeak_rate(cfg: dict) -> int:
    try:
        return int(cfg.get("espeak_rate", espeak_engine.DEFAULT_RATE))
    except (TypeError, ValueError):
        return espeak_engine.DEFAULT_RATE


ESPEAK_RATE = _espeak_rate(CONFIG)
PIPER_AUTO_DOWNLOAD = bool(CONFIG.get("piper_auto_download", True))
# After an edge-tts failure, skip it for this long so every queued message
# does not wait on a dead service before falling back.
EDGE_RETRY_SECONDS = 60
edge_down_until = 0.0

# IRC endpoint. The environment override lets local end-to-end tests and the
# fake-IRC harness point the listener at 127.0.0.1 without touching DNS.
IRC_HOST = os.environ.get("TWITCHTTS_IRC_HOST", "irc.chat.twitch.tv")
try:
    IRC_PORT = int(os.environ.get("TWITCHTTS_IRC_PORT", "6667"))
except ValueError:
    IRC_PORT = 6667

# Liveness of the Twitch connection. After sleep or a network change the
# socket is often half-open: reads never fail and never return, and the
# engine went silent until restarted. With no line from Twitch for
# IRC_IDLE_SECONDS the listener sends its own PING; no answer within
# IRC_PONG_SECONDS means the link is dead and it reconnects.
IRC_CONNECT_TIMEOUT = 15.0
IRC_POLL_SECONDS = 5.0
IRC_IDLE_SECONDS = 60.0
IRC_PONG_SECONDS = 15.0
IRC_RETRY_SECONDS = 5.0
# The live connection, so a wake-up can drop or check it from outside the
# read loop. Only touched on the event loop.
irc_link: dict = {"writer": None, "last_rx": 0.0, "ping_sent_at": None}


# Each engine keeps its own voice: names are engine-specific, so switching
# engine must never carry an edge-tts name into Piper or SAPI (or back).
# server_voice is the edge-tts voice; PIPER_VOICE, SYSTEM_VOICE and
# ESPEAK_VOICE the others.
def voice_for(mode: str) -> str:
    if mode == "piper":
        return PIPER_VOICE
    if mode == "system":
        return SYSTEM_VOICE
    if mode == "espeak":
        return ESPEAK_VOICE
    if mode == "kitten":
        return KITTEN_VOICE
    if mode == "pocket":
        return POCKET_VOICE
    if mode == "azure":
        return AZURE_VOICE
    return server_voice


def current_voice() -> str:
    """The voice the active engine speaks with."""
    return voice_for(TTS_MODE)


# The config key that holds each engine's voice.
VOICE_KEYS = {
    "edge": "tts_voice",
    "piper": "piper_voice",
    "system": "system_voice",
    "espeak": "espeak_voice",
    "kitten": "kitten_voice",
    "pocket": "pocket_voice",
    "azure": "azure_voice",
}
# One writer at a time: the HTTP server handles requests on threads.
config_write_lock = threading.Lock()


def latest_config() -> dict:
    """CONFIG updated with what is on disk now.

    The desktop window writes config.json too (``setup_done`` after the
    first-launch downloads), so saving CONFIG alone would undo its changes.
    """
    try:
        with open(get_config_path(), encoding="utf-8-sig") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = None
    return {**CONFIG, **saved} if isinstance(saved, dict) else dict(CONFIG)


def remember_choice(changes: dict) -> None:
    """Save an engine or voice picked in the window, for the next launch."""
    global CONFIG
    with config_write_lock:
        merged = {**latest_config(), **changes}
        try:
            save_config(merged)
        except OSError as exc:
            # The choice still applies now; it is only lost on restart.
            app_log(f"Could not save the engine choice: {exc}", level="error")
            return
        CONFIG = merged


def set_voice_for(mode: str, voice: str) -> None:
    global server_voice, PIPER_VOICE, SYSTEM_VOICE, ESPEAK_VOICE
    global KITTEN_VOICE, POCKET_VOICE, AZURE_VOICE
    if mode == "piper":
        if voice != PIPER_VOICE:
            PIPER_VOICE = voice
            # Picked by the user: download it even with auto-download off.
            # Loaded only when Piper is speaking; otherwise it loads (and
            # downloads) when Piper is next switched to.
            if TTS_MODE == "piper":
                threading.Thread(
                    target=prepare_piper, kwargs={"download": True},
                    name="piper-prepare", daemon=True,
                ).start()
    elif mode == "system":
        SYSTEM_VOICE = voice
    elif mode == "espeak":
        ESPEAK_VOICE = voice
    elif mode in MODEL_ENGINES:
        if voice == voice_for(mode):
            return
        if mode == "kitten":
            KITTEN_VOICE = voice
        else:
            POCKET_VOICE = voice
        # The voice may need a download. Only when the engine is speaking;
        # otherwise it is fetched on the next switch to it.
        if TTS_MODE == mode:
            start_preparing(mode)
    elif mode == "azure":
        AZURE_VOICE = voice
    else:
        server_voice = voice


system_voices_cache: list[dict] | None = None
system_voices_lock = threading.Lock()



def quiet_connection_errors(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    """Ignore normal browser disconnects while preserving other loop errors."""
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
        return
    loop.default_exception_handler(context)


def close_writer(writer: asyncio.StreamWriter) -> None:
    """Close an asyncio stream unless it has already started closing."""
    if writer.is_closing():
        return
    writer.close()


# ---------------------------------------------------------------------------
# Per-user voice overrides (host-audio mode): viewers pick a voice with the
# ``!voice <name>`` chat command; their messages are synthesized with it.
# Persisted next to config.json as user_voices.json.
# ---------------------------------------------------------------------------
USER_VOICES_PATH = Path(get_config_dir()) / "user_voices.json"
user_voices: dict[str, str] = {}
user_voices_lock = threading.Lock()


def load_user_voices() -> None:
    """Load persisted per-user voice overrides from disk."""
    global user_voices
    try:
        with open(USER_VOICES_PATH, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            user_voices = {str(k).lower(): str(v) for k, v in loaded.items() if str(v)}
    except (OSError, json.JSONDecodeError):
        user_voices = {}


def save_user_voices() -> None:
    """Persist per-user voice overrides to disk."""
    try:
        USER_VOICES_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(USER_VOICES_PATH, "w", encoding="utf-8") as f:
            json.dump(user_voices, f, indent=2, ensure_ascii=False)
    except OSError as exc:
        app_log(f"Could not save user voices: {exc}", level="error")


def canonical_voice(name: str) -> str | None:
    """Return the canonical edge-tts ShortName for a fuzzy (case/hyphen-insensitive) match."""

    def normalize(value: str) -> str:
        return re.sub(r"[\s_-]+", "", value.strip().lower())

    target = normalize(name)
    for voice in get_active_voices():
        if isinstance(voice, dict) and normalize(str(voice.get("name", ""))) == target:
            return voice["name"]
    return None


def resolve_voice(user: str) -> str:
    """The voice to use for a user's message: personal override or default."""
    with user_voices_lock:
        override = user_voices.get(user.lower())
    if override:
        try:
            names = {v.get("name") for v in get_active_voices() if isinstance(v, dict)}
        except Exception:  # noqa: BLE001 - voice list unavailable, use the default
            names = set()
        if override in names:
            return override
    return current_voice()


def handle_voice_command(user: str, arg: str) -> None:
    """Process a viewer's ``!voice`` command (host-audio mode only).

    Feedback is log-only: command confirmations never produce audio.
    """
    if not audio_enabled:
        return
    key = user.lower()
    if not arg or arg.lower() in ("status", "?"):
        current = user_voices.get(key) or current_voice()
        app_log(f"Voice for {user}: {current}")
        return
    if arg.lower() in ("reset", "default", "off"):
        with user_voices_lock:
            had = user_voices.pop(key, None)
            if had is not None:
                save_user_voices()
        app_log(
            f"Voice override for {user} removed"
            if had
            else f"No voice override for {user}"
        )
        return
    canonical = canonical_voice(arg)
    if canonical is None:
        app_log(f"Unknown voice {arg} from {user}")
        return
    with user_voices_lock:
        user_voices[key] = canonical
        save_user_voices()
    app_log(f"Voice for {user} set to {canonical}")


def app_log(message: str, level: str = "info") -> None:
    """Store a log entry and broadcast it to currently connected browsers."""
    entry = {
        "type": "log",
        "level": level,
        "message": message,
        "time": datetime.now().strftime("%H:%M:%S"),
    }

    with log_lock:
        log_buffer.append(entry)

    print(f"[{entry['time']}] {message}", flush=True)

    # Feed the status tracker used by /api/status and the tray shell.
    if level == "error":
        ENGINE_STATUS["last_error"] = message
        ENGINE_STATUS["last_error_at"] = time.time()
    elif "Connected anonymously" in message:
        ENGINE_STATUS["irc_connected"] = True
        ENGINE_STATUS["ever_connected"] = True
    elif "IRC connection lost" in message:
        ENGINE_STATUS["irc_connected"] = False

    if main_loop and main_loop.is_running():
        asyncio.run_coroutine_threadsafe(broadcast(json.dumps(entry)), main_loop)


LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
TRUSTED_FETCH_SITES = ("same-origin", "none")


def host_allowed(host_header: str | None) -> bool:
    """Accept only loopback ``Host`` values (DNS-rebinding defence).

    A rebound name (``evil.example``) that resolves to 127.0.0.1 arrives with
    its own name in the Host header, so refusing anything but loopback keeps
    the API and the UI out of reach. A missing Host (HTTP/1.0 clients, curl)
    is allowed.
    """
    if host_header is None:
        return True
    value = host_header.strip().lower()
    if value.startswith("["):  # [::1]:8080
        name = value.partition("]")[0].lstrip("[")
    elif value.count(":") == 1:  # name:port
        name, _, port = value.partition(":")
        if port and not port.isdigit():
            return False
    else:
        name = value
    return name.rstrip(".") in LOOPBACK_HOSTS


def fetch_site_allowed(site: str | None, origin: str | None = None) -> bool:
    """Reject requests the browser marks as coming from another site.

    ``Sec-Fetch-Site`` cannot be forged by page script, so this closes the
    "img tag with Referrer-Policy: no-referrer" hole even when Origin and
    Referer are absent. ``same-site`` is allowed only with a loopback Origin:
    the UI on port 8080 talks to the SSE and API ports, which is same-site but
    not same-origin. Any other site gets 403. Requests from non-browser
    clients send no such header and pass.
    """
    if not site:
        return True
    value = site.strip().lower()
    if value in TRUSTED_FETCH_SITES:
        return True
    return value == "same-site" and origin is not None and origin_allowed(origin)


def origin_allowed(origin: str | None) -> bool:
    """Allow empty origins (curl/CLI) and loopback browser origins.

    This prevents random websites from triggering TTS or reading chat through
    the user's browser while keeping same-machine tooling working.
    """
    if not origin:
        return True
    try:
        host = urllib.parse.urlparse(origin).hostname or ""
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def header_value(request_text: str, name: str) -> str | None:
    """Read one header from a raw HTTP request head (case-insensitive)."""
    wanted = name.lower()
    for line in request_text.split("\r\n")[1:]:
        key, _, value = line.partition(":")
        if key.strip().lower() == wanted:
            return value.strip()
    return None


def header_origin(request_text: str) -> str | None:
    """Extract the Origin (or Referer) header from a raw HTTP request."""
    return header_value(request_text, "origin") or header_value(request_text, "referer")


STATIC_TOP_LEVEL = {"/", "/index.html", "/styles.css", "/favicon.ico"}
STATIC_PREFIXES = ("/assets/",)
STATIC_EXTENSIONS = (".html", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg",
                     ".webp", ".gif", ".ico", ".woff", ".woff2")


def web_ui_active() -> bool:
    """Serve the browser page when enabled, or when it is the only audio output."""
    return WEB_UI_ENABLED or not audio_enabled


def static_path_allowed(path: str) -> bool:
    """Only the UI files are public.

    Everything else in the bundle directory (config.json, sources, voice
    files) must stay unreachable, both in a checkout and in a frozen build.
    """
    if path in STATIC_TOP_LEVEL:
        return True
    if not path.startswith(STATIC_PREFIXES):
        return False
    if ".." in path or "\\" in path or "\x00" in path:
        return False
    return path.lower().endswith(STATIC_EXTENSIONS)


def check_cooldown(user: str) -> bool:
    """Return True when a user may speak, enforcing a per-user cooldown."""
    if COOLDOWN_SECONDS <= 0:
        return True
    now = time.monotonic()
    with last_speak_lock:
        last = last_speak_time.get(user)
        if last is not None and now - last < COOLDOWN_SECONDS:
            return False
        last_speak_time[user] = now
        if len(last_speak_time) > 1000:
            for name, last_at in list(last_speak_time.items()):
                if now - last_at > 600:
                    del last_speak_time[name]
    return True


def broadcast_control_state() -> None:
    """Broadcast the current host-audio state and queue depth to browsers."""
    if not main_loop or not main_loop.is_running():
        return
    payload = json.dumps(
        {
            "type": "control",
            "muted": audio_state["muted"],
            "volume": audio_state["volume"],
            "queue_size": speech_queue.qsize() if speech_queue else 0,
        }
    )
    asyncio.run_coroutine_threadsafe(broadcast(payload), main_loop)


def set_muted(muted: bool) -> None:
    """Mute or unmute host audio and notify connected browsers."""
    audio_state["muted"] = bool(muted)
    if audio_player is not None:
        audio_player.set_muted(audio_state["muted"])
    broadcast_control_state()


def adjust_volume(delta: float) -> None:
    """Adjust the host-audio volume by a step and notify connected browsers."""
    audio_state["volume"] = max(0.0, min(1.0, audio_state["volume"] + delta))
    if audio_player is not None:
        audio_player.set_volume(audio_state["volume"])
    broadcast_control_state()


def enqueue_speech(user: str, text: str, first: bool = False, alert: bool = False) -> None:
    """Add a chat message to the host-audio queue, dropping the oldest when full.

    ``alert`` marks a Twitch alert: it is spoken as given, in the default
    voice, with no join or name prefix.
    """
    if speech_queue is None:
        return
    if speech_queue.full():
        try:
            speech_queue.get_nowait()
        except queue.Empty:
            pass
        app_log("Audio queue full: dropped oldest message", level="warn")
    voice = current_voice() if alert else resolve_voice(user)
    speech_queue.put_nowait((user, text, voice, first, alert))
    broadcast_control_state()


def audio_worker() -> None:
    """Synthesize queued chat messages and play them on the host speakers."""
    while True:
        if speech_queue is None:
            return
        item = speech_queue.get()
        if item is None:
            return
        user, text, _queued_voice, first, alert = item
        # Hold the queue while the engine is being switched, so messages
        # are not spoken by a half-loaded engine or dropped.
        engine_ready.wait()
        if engine_stopping.is_set():
            return
        # Resolve the voice now, not at enqueue: the engine may have changed
        # while the message waited, and voice names are engine-specific.
        voice = current_voice() if alert else resolve_voice(user)
        # Decide the name prefix now, in playback order, so "the speaker
        # changed" matches what the audience hears. Alerts carry their own.
        spoken = text if alert else speakers.compose(user, text, first)
        try:
            mp3 = generate_tts_audio_sync(spoken, voice)
        except Exception as exc:
            app_log(f"TTS generation failed for {user}: {exc}", level="error")
            continue
        if audio_player is None:
            continue
        if not audio_player.play(mp3):
            continue
        if not alert:
            speakers.mark_spoken(user)
        app_log(f"Now speaking: {user}: {spoken}")
        payload = json.dumps({"type": "now_playing", "user": user, "text": text})
        if main_loop and main_loop.is_running():
            asyncio.run_coroutine_threadsafe(broadcast(payload), main_loop)


def alert_speech(alert: "twitch_events.Alert") -> str:
    """The words to say for an alert: its line, then the viewer's message."""
    message = sanitize_chat_text(alert.message, [], third_party_emotes) if alert.message else ""
    if len(message) > MAX_CHARS:
        message = message[:MAX_CHARS].rsplit(" ", 1)[0] or message[:MAX_CHARS]
    return f"{alert.line} {message}".strip()


def on_twitch_alert(alert: "twitch_events.Alert") -> None:
    """Speak a Twitch alert. Called on the event loop."""
    text = alert_speech(alert)
    if not text:
        return
    app_log(f"Twitch alert ({alert.kind}): {text}")
    if audio_enabled:
        enqueue_speech(alert.user, text, alert=True)
        return
    event = {"type": "chat", "user": alert.user, "text": text, "speak": text, "alert": alert.kind}
    if main_loop and main_loop.is_running():
        asyncio.run_coroutine_threadsafe(broadcast(json.dumps(event)), main_loop)


def read_by_alerts(tags: dict) -> bool:
    """True when a chat line is also an alert that will be read already.

    A cheer is a chat message with a ``bits`` tag, and a channel point
    reward with text arrives as a chat message with ``custom-reward-id``.
    When those alerts are on, reading the chat line too would say it twice.
    """
    subscribed = twitch_alerts.subscribed_now()
    if tags.get("bits") and "cheer" in subscribed:
        return True
    if tags.get("custom-reward-id") and "redeem" in subscribed:
        return True
    return False


def _console_key(key: str) -> None:
    """Handle a single console keypress for host-audio controls."""
    if key == "m":
        set_muted(not audio_state["muted"])
        app_log(f"{'Muted' if audio_state['muted'] else 'Unmuted'} host audio")
    elif key in ("+", "="):
        adjust_volume(0.05)
        app_log(f"Volume {int(audio_state['volume'] * 100)}%")
    elif key == "-":
        adjust_volume(-0.05)
        app_log(f"Volume {int(audio_state['volume'] * 100)}%")
    elif key == "s":
        if audio_player is not None:
            audio_player.skip()
        app_log("Skipped current message")
    elif key == "q":
        app_log("Press Ctrl+C to stop the engine")


def console_controls_windows() -> None:
    """Poll Windows console keys for host-audio controls."""
    import msvcrt

    app_log("Audio keys: [m] mute  [+/-] volume  [s] skip  [q] quit")
    while True:
        if msvcrt.kbhit():
            _console_key(msvcrt.getwch().lower())
        time.sleep(0.05)


def console_controls_prompt() -> None:
    """Fallback console controls using line input (non-Windows)."""
    app_log("Audio keys: [m] mute  [+/-] volume  [s] skip  [q] quit")
    while True:
        try:
            key = input("audio> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return
        if key:
            _console_key(key[0])


def start_console_controls() -> None:
    """Start the host-audio console control loop in a background thread."""
    try:
        import msvcrt  # noqa: F401
    except ImportError:
        threading.Thread(
            target=console_controls_prompt, name="console-controls", daemon=True
        ).start()
    else:
        threading.Thread(
            target=console_controls_windows, name="console-controls", daemon=True
        ).start()


def edge_tts_module():
    """Import edge-tts on first use.

    edge-tts and the aiohttp stack under it add about 19 MB to the engine,
    a third of its idle size. On Piper, SAPI or eSpeak it is never loaded
    unless the engine falls back to it.
    """
    import edge_tts

    return edge_tts


async def generate_edge_tts(text: str, voice: str) -> bytes:
    """Synthesize MP3 bytes with edge-tts (cloud)."""
    if not voice or not voice.endswith("Neural"):
        # Fallback from another engine: its voice names mean nothing here.
        voice = server_voice if server_voice.endswith("Neural") else "en-US-JennyNeural"
    communicate = edge_tts_module().Communicate(text, voice)
    audio = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            data = chunk.get("data")
            if data is not None:
                audio.extend(data)
    if not audio:
        raise RuntimeError("edge-tts returned no audio")
    return bytes(audio)


def generate_piper_tts(text: str, voice: str) -> bytes:
    """Synthesize WAV bytes with Piper (offline)."""
    name = piper_engine.resolve(voice, PIPER_VOICE)
    if name is None:
        raise RuntimeError("no Piper voice installed yet")
    return piper_engine.synthesize(text, name)


def generate_espeak_tts(text: str, voice: str) -> bytes:
    """Synthesize WAV bytes with eSpeak NG (offline, no model in RAM)."""
    return espeak_engine.synthesize(
        text, espeak_engine.resolve(voice, ESPEAK_VOICE), ESPEAK_RATE
    )


def generate_model_tts(mode: str, text: str, voice: str) -> bytes:
    """Synthesize WAV bytes with Kitten or Pocket (offline)."""
    engine = MODEL_ENGINES[mode]
    name = engine.resolve(voice, voice_for(mode))
    if name is None:
        raise RuntimeError("no voice downloaded yet")
    return engine.synthesize(text, name)


TTS_ENGINES = {
    "azure": lambda text, voice: azure_engine.synthesize(text, voice),
    "kitten": lambda text, voice: generate_model_tts("kitten", text, voice),
    "pocket": lambda text, voice: generate_model_tts("pocket", text, voice),
    "edge": lambda text, voice: asyncio.run(generate_edge_tts(text, voice)),
    "espeak": lambda text, voice: generate_espeak_tts(text, voice),
    "piper": lambda text, voice: generate_piper_tts(text, voice),
    "system": lambda text, voice: generate_system_tts(text, voice),
}


def engine_chain() -> list[str]:
    """The active engine first, then the fallbacks that can run here."""
    chain = [TTS_MODE]
    if TTS_FALLBACK:
        chain += [m for m in FALLBACK_MODES if m != TTS_MODE and mode_unsupported(m) is None]
    return chain


def _short_error(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    text = text.split(", url=")[0]  # edge-tts errors carry a long token URL
    return text if len(text) <= 160 else text[:157] + "..."


def generate_tts_audio_sync(text: str, voice: str) -> bytes:
    """Synthesize with the active engine, falling back down the chain.

    Returns MP3 (edge, Azure) or WAV (the offline engines) bytes; the player and the
    browser both accept either.
    """
    global edge_down_until
    chain = engine_chain()
    failures: list[str] = []
    for mode in chain:
        if mode == "edge" and len(chain) > 1 and time.time() < edge_down_until:
            continue
        try:
            # Voice names are engine-specific: fallbacks use their own voice.
            audio = TTS_ENGINES[mode](text, voice if mode == TTS_MODE else voice_for(mode))
        except Exception as exc:  # noqa: BLE001 - any failure moves down the chain
            if mode == "edge":
                edge_down_until = time.time() + EDGE_RETRY_SECONDS
            failures.append(f"{ENGINE_NAMES[mode]}: {_short_error(exc)}")
            continue
        if mode == "edge":
            edge_down_until = 0.0
        if mode == TTS_MODE and mode != "piper" and piper_engine.loaded_voices():
            # Piper was only loaded to cover for a failure: the active
            # engine works again, so give its model's memory back.
            piper_engine.unload_all()
        if mode != TTS_MODE and failures:
            app_log(
                f"{'; '.join(failures)} - spoke with {ENGINE_NAMES[mode]} instead",
                level="warn",
            )
        return audio
    raise RuntimeError("; ".join(failures) or "no TTS engine available")


# Cleared while the engine is being switched: the audio worker holds the
# queue until the new engine is loaded.
engine_ready = threading.Event()
engine_ready.set()
# Set by shutdown(): a worker released from engine_ready must not start
# synthesizing (and so restart the Piper helper) on its way out.
engine_stopping = threading.Event()
engine_switch_lock = threading.Lock()


def _release_engine(mode: str) -> None:
    """Free what an engine holds in memory once it is no longer active."""
    global cached_voices
    if mode == "piper":
        piper_engine.unload_all()
    elif mode in MODEL_ENGINES:
        MODEL_ENGINES[mode].unload_all()
    elif mode == "azure":
        azure_engine.forget_voices()
    elif mode == "system" and sapi_engine.available():
        sapi_engine.close()
    elif mode == "edge":
        with voices_lock:
            cached_voices = None


def _load_engine(mode: str) -> None:
    """Load what an engine needs before it speaks."""
    if mode == "piper":
        # Switching to Piper is the user's choice: fetch the voice if needed.
        prepare_piper(download=True)
    elif mode in MODEL_ENGINES:
        prepare_model(mode)
    elif mode == "edge":
        edge_tts_module()


def switch_engine(mode: str) -> bool:
    """Make ``mode`` the active engine, holding the queue while it loads.

    Unloads the previous engine, loads the new one in a background thread
    and resumes the queue when it is ready. Returns False when ``mode`` is
    already active.
    """
    global TTS_MODE
    with engine_switch_lock:
        old = TTS_MODE
        if mode == old:
            return False
        engine_ready.clear()
        TTS_MODE = mode
    waiting = speech_queue.qsize() if speech_queue else 0
    app_log(
        f"Switching engine {ENGINE_NAMES[old]} -> {ENGINE_NAMES[mode]}"
        + (f": holding {waiting} queued messages" if waiting else "")
    )

    def run() -> None:
        try:
            _release_engine(old)
            _load_engine(mode)
        except Exception as exc:  # noqa: BLE001 - fallback still covers it
            app_log(f"Loading {ENGINE_NAMES[mode]} failed: {_short_error(exc)}", level="warn")
        finally:
            with engine_switch_lock:
                if TTS_MODE == mode:
                    engine_ready.set()
            left = speech_queue.qsize() if speech_queue else 0
            if TTS_MODE == mode:
                app_log(
                    f"{ENGINE_NAMES[mode]} ready"
                    + (f": resuming {left} queued messages" if left else "")
                )

    threading.Thread(target=run, name="engine-switch", daemon=True).start()
    return True


def prepare_piper(download: bool = False) -> None:
    """Download (if allowed) and load the Piper voice so fallback is instant.

    ``download``: the user picked this voice, so fetch it even when
    ``piper_auto_download`` (meant for the first-run default) is off.
    """
    if not piper_engine.available():
        return
    # The desktop app's first-launch window is asking which voices to
    # download: leave the choice (and the bandwidth) to the user.
    auto = PIPER_AUTO_DOWNLOAD and not os.environ.get(packs.SETUP_PENDING_ENV)
    try:
        if (
            piper_engine.needs_language_pack(PIPER_VOICE)
            and packs.get(piper_engine.LANGUAGE_PACK)
            and not packs.is_installed(piper_engine.LANGUAGE_PACK)
            and (auto or download)
        ):
            piper_engine.unload_all()  # the helper holds the pack's files open
            packs.install(piper_engine.LANGUAGE_PACK, log=app_log)
        name = piper_engine.resolve(PIPER_VOICE, PIPER_VOICE)
        if name != PIPER_VOICE and (auto or download):
            piper_engine.ensure_voice(PIPER_VOICE, log=app_log)
            name = PIPER_VOICE
        if name is None and os.environ.get(packs.SETUP_PENDING_ENV):
            app_log("No Piper voice yet: pick one in the voice setup window")
            return
        if name is None:
            app_log(
                "No Piper voice installed and piper_auto_download is off - "
                "offline fallback unavailable",
                level="warn",
            )
            return
        piper_engine.preload(name)
        app_log(f"Piper offline voice ready: {name}")
    except Exception as exc:  # noqa: BLE001 - optional engine, never fatal
        app_log(f"Piper unavailable: {_short_error(exc)}", level="warn")
        return
    _announce_voices("piper")


def _announce_voices(mode: str) -> None:
    """Tell open pages the voice list again: a download changes its labels."""
    if TTS_MODE == mode and main_loop and main_loop.is_running():
        asyncio.run_coroutine_threadsafe(
            broadcast(json.dumps({"type": "voices", "voices": get_active_voices()})),
            main_loop,
        )


def prepare_model(mode: str) -> None:
    """Download (first time) and load the picked Kitten or Pocket voice."""
    engine, voice, name = MODEL_ENGINES[mode], voice_for(mode), ENGINE_NAMES[mode]
    known = {v["name"] for v in engine.list_voices()}
    try:
        if voice not in known:
            app_log(f"{name} has no voice {voice}, using {engine.DEFAULT_VOICE}", level="warn")
            voice = engine.DEFAULT_VOICE
        engine.ensure_voice(voice, log=app_log)
        # Switched away or stopped during the download: load nothing.
        if TTS_MODE == mode and not engine_stopping.is_set():
            engine.preload(voice)
            app_log(f"{name} voice ready: {voice}")
    except Exception as exc:  # noqa: BLE001 - the fallback engines cover it
        app_log(f"{name} unavailable: {_short_error(exc)}", level="warn")
        return
    _announce_voices(mode)


def start_preparing(mode: str) -> None:
    threading.Thread(target=prepare_model, args=(mode,), name=f"{mode}-prepare", daemon=True).start()


def _no_window_flags() -> int:
    """Hide the console of child processes (frozen windowed exe)."""
    if os.name == "nt":
        return subprocess.CREATE_NO_WINDOW
    return 0


# Set when in-process SAPI failed once; PowerShell is used from then on.
sapi_direct_failed = False


def _sapi_direct_ok() -> bool:
    return sapi_engine.available() and not sapi_direct_failed


def _sapi_direct_broke(exc: Exception) -> None:
    global sapi_direct_failed
    sapi_direct_failed = True
    app_log(
        f"Windows voices via COM failed ({_short_error(exc)}); using PowerShell instead",
        level="warn",
    )


def list_system_voices() -> list[dict]:
    """Enumerate Windows SAPI voices (cached). Offline mode."""
    global system_voices_cache
    with system_voices_lock:
        if system_voices_cache is not None:
            return system_voices_cache
    if _sapi_direct_ok():
        try:
            result = sapi_engine.list_voices()
        except Exception as exc:  # noqa: BLE001 - fall back to PowerShell
            _sapi_direct_broke(exc)
        else:
            with system_voices_lock:
                system_voices_cache = result
            return result
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.GetInstalledVoices() | ForEach-Object { "
        "$v = $_.VoiceInfo; "
        "[PSCustomObject]@{ Name = $v.Name; Culture = $v.Culture.Name; Gender = $v.Gender } "
        "} | ConvertTo-Json -Compress"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_no_window_flags(),
        ).stdout.strip()
        voices = json.loads(out) if out else []
        if isinstance(voices, dict):
            voices = [voices]
        result = [
            {
                "name": v["Name"],
                "gender": str(v.get("Gender", "")),
                "locale": str(v.get("Culture", "")),
                "label": f"{v['Name']} ({v.get('Gender', '')}, {v.get('Culture', '')})",
            }
            for v in voices
            if v.get("Name")
        ]
        with system_voices_lock:
            system_voices_cache = result
        return result
    except Exception as exc:
        app_log(f"Could not enumerate system voices: {exc}", level="warn")
        return []


def generate_system_tts(text: str, voice: str) -> bytes:
    """Synthesize speech with Windows SAPI and return WAV bytes (offline).

    In-process through COM when comtypes is there; otherwise, or after COM
    failed once, through a PowerShell process per message.
    """
    if _sapi_direct_ok():
        try:
            return sapi_engine.synthesize(text, voice)
        except Exception as exc:  # noqa: BLE001
            if "not installed" in str(exc):
                raise  # a missing voice is not a COM failure
            _sapi_direct_broke(exc)
    return _generate_system_tts_powershell(text, voice)


def _generate_system_tts_powershell(text: str, voice: str) -> bytes:
    # Args are embedded base64-encoded: -Command joins trailing args with
    # spaces into the script text, so passing them as args breaks parsing.
    text_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    voice_b64 = base64.b64encode((voice or "").encode("utf-8")).decode("ascii")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + text_b64 + "')); "
        "$vname = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + voice_b64 + "')); "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "if ($vname) { $s.SelectVoice($vname) }; "
        "$m = New-Object System.IO.MemoryStream; "
        "$s.SetOutputToWaveStream($m); "
        "$s.Speak($text); "
        "$s.SetOutputToNull(); "
        "[Convert]::ToBase64String($m.ToArray())"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=_no_window_flags(),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(proc.stderr.strip() or "System TTS synthesis failed")
    return base64.b64decode(proc.stdout.strip())


def get_voices_for(mode: str) -> list[dict]:
    """The voice list for one TTS engine."""
    if mode == "system":
        return list_system_voices() if os.name == "nt" else []
    if mode == "piper":
        return piper_engine.list_voices()
    if mode == "espeak":
        return espeak_engine.list_voices() if espeak_engine.available() else []
    if mode == "kitten":
        return kitten_engine.list_voices()
    if mode == "pocket":
        return pocket_engine.list_voices()
    if mode == "azure":
        return azure_engine.list_voices()
    return get_cached_voices()


def get_active_voices() -> list[dict]:
    """The voice list for the active TTS mode."""
    return get_voices_for(TTS_MODE)


async def list_voices() -> list[dict]:
    """Fetch Edge TTS voices and convert them to the browser-facing format."""
    voices = await edge_tts_module().list_voices()
    return [
        {
            "name": voice["ShortName"],
            "gender": voice["Gender"],
            "locale": voice["Locale"],
            "label": f"{voice['ShortName']} ({voice['Gender']}, {voice['Locale']})",
        }
        for voice in voices
    ]


def get_cached_voices() -> list[dict]:
    """Return the cached voice list, loading it safely from any server thread."""
    global cached_voices
    with voices_lock:
        if cached_voices is not None:
            return cached_voices

    if main_loop and main_loop.is_running():
        future = asyncio.run_coroutine_threadsafe(list_voices(), main_loop)
        voices = future.result(timeout=30)
    else:
        voices = asyncio.run(list_voices())

    with voices_lock:
        cached_voices = voices
    return voices


async def load_third_party_emotes() -> None:
    """Fetch BTTV/FFZ/7TV emote names off the event loop, best-effort."""
    global third_party_emotes
    channel = safe_channel(TWITCH_CHANNEL)
    if not channel:
        app_log("Emote filter skipped: twitch_channel is empty or invalid", level="warn")
        return
    try:
        names, info = await asyncio.to_thread(fetch_emote_names, channel)
        third_party_emotes = names
        app_log(f"Emote filter ready: {info}")
    except Exception as exc:
        app_log(f"Could not load third-party emotes: {exc}", level="warn")


async def preload_voices() -> None:
    """Warm up the voice list cache before handling HTTP requests."""
    if TTS_MODE != "edge":
        # Local voice lists are cheap and read on demand; fetching the
        # edge-tts list here would load edge-tts for nothing.
        return
    global cached_voices
    try:
        voices = await list_voices()
        with voices_lock:
            cached_voices = voices
        app_log(f"Loaded {len(voices)} neural voices")
    except Exception as exc:
        app_log(f"Failed to preload voices: {exc}", level="warn")


async def _write_to_clients(message: bytes) -> None:
    """Write an SSE frame to each client and remove failed connections."""
    if not connected_clients:
        return

    dead_clients: list[asyncio.StreamWriter] = []

    for client in list(connected_clients):
        try:
            client.write(message)
            await client.drain()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
            dead_clients.append(client)
        except Exception as exc:
            app_log(f"Removing disconnected client: {exc}", level="warn")
            dead_clients.append(client)

    for client in dead_clients:
        connected_clients.discard(client)


async def broadcast(payload: str) -> None:
    """Send a JSON payload as a server-sent event to all browser clients."""
    await _write_to_clients(f"data: {payload}\n\n".encode("utf-8"))


# Connect/disconnect lines are useful live, but replaying them to a client
# that is reconnecting turns the log pane into a loop of its own noise.
_SSE_NOISE_PREFIXES = ("SSE client connected:", "SSE client disconnected:")


def _is_connection_noise(entry: dict) -> bool:
    return str(entry.get("message", "")).startswith(_SSE_NOISE_PREFIXES)


async def send_log_history(writer: asyncio.StreamWriter) -> None:
    """Replay buffered log entries to a newly connected browser."""
    with log_lock:
        history = [entry for entry in log_buffer if not _is_connection_noise(entry)]

    for entry in history:
        message = f"data: {json.dumps(entry)}\n\n".encode("utf-8")
        writer.write(message)
    await writer.drain()


def english_voices(voices: list[dict]) -> list[dict]:
    """Prefer English voices, falling back to all voices if none are available."""
    filtered = [voice for voice in voices if voice["locale"].startswith("en-")]
    return filtered if filtered else voices


async def send_voice_list(writer: asyncio.StreamWriter) -> None:
    """Send the active-mode voice list to one client."""
    voices = get_active_voices()

    if not voices:
        return

    payload = json.dumps({"type": "voices", "voices": english_voices(voices)})
    writer.write(f"data: {payload}\n\n".encode("utf-8"))
    await writer.drain()


async def twitch_listener() -> None:
    """Keep the Twitch IRC connection alive and reconnect after failures."""
    while True:
        try:
            await _listen_to_twitch_chat()
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            app_log(
                f"IRC connection lost ({reason}). Reconnecting in {IRC_RETRY_SECONDS:g} seconds...",
                level="warn",
            )
            await asyncio.sleep(IRC_RETRY_SECONDS)


def send_irc_ping() -> bool:
    """Ask Twitch to answer now; the read loop drops the link if it does not.

    Event loop only. Returns False when there is no live connection.
    """
    writer = irc_link["writer"]
    if writer is None or writer.is_closing():
        return False
    if irc_link["ping_sent_at"] is None:
        irc_link["ping_sent_at"] = asyncio.get_running_loop().time()
        writer.write(b"PING :tmi.twitch.tv\r\n")
    return True


def drop_irc_connection() -> None:
    """Close the Twitch socket so the listener reconnects at once. Event loop only."""
    writer = irc_link["writer"]
    if writer is not None:
        close_writer(writer)


def on_system_resume(kind: str, detail: str) -> None:
    """Recover after sleep, hibernate or unlock. Called from watcher threads.

    After a real sleep the Twitch socket is dead, so it is dropped and
    reopened right away. After an unlock the machine kept running, so the
    link is only checked with a PING. Both reopen the audio device, which
    Windows may have switched or lost meanwhile.
    """
    if kind == power_events.RESUME:
        app_log(f"Woke up ({detail}): reconnecting to Twitch and reopening audio")
    else:
        app_log(f"{detail}: checking the Twitch connection and reopening audio")
    if audio_player is not None:
        audio_player.request_reset()
    if main_loop is not None and main_loop.is_running():
        action = drop_irc_connection if kind == power_events.RESUME else send_irc_ping
        main_loop.call_soon_threadsafe(action)


async def read_irc_line(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
    """Return the next line from Twitch, raising when the link has gone quiet.

    Wakes every IRC_POLL_SECONDS to check the link, so a PING asked for from
    outside (send_irc_ping) is noticed without waiting out the idle time.
    """
    loop = asyncio.get_running_loop()
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=IRC_POLL_SECONDS)
        except asyncio.TimeoutError:
            now = loop.time()
            sent = irc_link["ping_sent_at"]
            if sent is not None:
                if now - sent > IRC_PONG_SECONDS:
                    raise ConnectionError(
                        f"no reply from Twitch for {int(now - irc_link['last_rx'])} seconds"
                    ) from None
            elif now - irc_link["last_rx"] > IRC_IDLE_SECONDS:
                send_irc_ping()
                await writer.drain()
            continue
        irc_link["last_rx"] = loop.time()
        irc_link["ping_sent_at"] = None
        return line


def parse_irc_line(line: str) -> dict:
    """Parse a single IRCv3 line into tags/prefix/command/params.

    Handles the optional ``@tag=value;...`` prefix that Twitch sends once
    ``twitch.tv/tags`` capability is requested.
    """
    tags: dict[str, str] = {}
    rest = line

    if rest.startswith("@"):
        tag_str, _, rest = rest[1:].partition(" ")
        for pair in tag_str.split(";"):
            key, _, value = pair.partition("=")
            tags[key] = value

    prefix = ""
    if rest.startswith(":"):
        prefix, _, rest = rest[1:].partition(" ")

    command, _, params = rest.partition(" ")

    trailing = ""
    if " :" in params:
        params, _, trailing = params.partition(" :")
    elif params.startswith(":"):
        trailing = params[1:]
        params = ""

    return {
        "tags": tags,
        "prefix": prefix,
        "command": command,
        "params": params,
        "trailing": trailing,
    }


def parse_emote_ranges(emotes_tag: str) -> list[tuple[int, int]]:
    """Parse the Twitch ``emotes`` tag into a flat list of (start, end).

    Format: ``id:start-end,start-end/id:start-end`` with inclusive indices.
    """
    ranges: list[tuple[int, int]] = []
    if not emotes_tag:
        return ranges
    for chunk in emotes_tag.split("/"):
        _id, _, positions = chunk.partition(":")
        if not positions:
            continue
        for pos in positions.split(","):
            start_s, _, end_s = pos.partition("-")
            try:
                ranges.append((int(start_s), int(end_s)))
            except ValueError:
                continue
    return ranges


_CHANNEL_PREFIX = re.compile(r"^[a-z0-9_]{1,25}")
TWITCH_LOGIN_MAX = 25


def safe_channel(name: str) -> str:
    """A Twitch login safe to put in an IRC command.

    Twitch logins are ``[a-z0-9_]{1,25}``. Everything from the first other
    character on is dropped, so a configured channel such as
    ``foo\\r\\nQUIT :x`` cannot end the JOIN line early and inject another
    IRC command.
    """
    cleaned = str(name).strip().lower().lstrip("#").lstrip()
    match = _CHANNEL_PREFIX.match(cleaned)
    return match.group(0) if match else ""


def join_message(channel: str) -> bytes:
    """The JOIN line for ``channel``, or empty bytes when the name is unusable."""
    name = safe_channel(channel)
    return f"JOIN #{name}\r\n".encode("utf-8") if name else b""


async def _listen_to_twitch_chat() -> None:
    """Read Twitch IRC, filter eligible messages, and publish chat events."""
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(IRC_HOST, IRC_PORT), timeout=IRC_CONNECT_TIMEOUT
    )
    irc_link["writer"] = writer
    irc_link["last_rx"] = asyncio.get_running_loop().time()
    irc_link["ping_sent_at"] = None
    try:
        await _read_twitch_chat(reader, writer)
    finally:
        if irc_link["writer"] is writer:
            irc_link["writer"] = None
            irc_link["ping_sent_at"] = None
        close_writer(writer)


async def _read_twitch_chat(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Join the channel and handle chat lines until the link fails."""
    # Request IRCv3 tags so Twitch tells us the exact emote character ranges.
    writer.write(b"CAP REQ :twitch.tv/tags\r\n")
    writer.write(b"NICK justinfan12345\r\n")
    join = join_message(TWITCH_CHANNEL)
    if not join:
        raise RuntimeError(f"twitch_channel is empty or invalid: {TWITCH_CHANNEL!r}")
    writer.write(join)
    await writer.drain()

    app_log(f"Connected anonymously to #{TWITCH_CHANNEL} (tags enabled)")

    while True:
        line = await read_irc_line(reader, writer)
        if not line:
            raise ConnectionError("IRC connection closed")

        message = line.decode("utf-8", errors="replace").strip()

        if message.startswith("PING"):
            writer.write(b"PONG :tmi.twitch.tv\r\n")
            await writer.drain()
            continue

        if "PRIVMSG" not in message:
            continue

        parsed = parse_irc_line(message)
        if parsed["command"] != "PRIVMSG":
            continue

        user = parsed["prefix"].split("!")[0] or parsed["tags"].get("display-name", "chat")
        raw_text = parsed["trailing"]
        emote_ranges = parse_emote_ranges(parsed["tags"].get("emotes", ""))

        # Viewer voice command (!voice <name> | reset | status). Host audio only.
        lower_raw = raw_text.strip().lower()
        if lower_raw.startswith("!voice") and (len(lower_raw) == 6 or lower_raw[6] in (" ", "\t")):
            handle_voice_command(user, raw_text[6:].strip())
            continue

        if read_by_alerts(parsed["tags"]):
            continue

        text = sanitize_chat_text(raw_text, emote_ranges, third_party_emotes)

        # Ignore empty or overly long messages.
        # Special users can speak without the command prefix; everyone else
        # must start messages with the configured prefix (default "!tts")
        # unless prefix requirement is disabled (require_prefix=false).
        is_special_user = user.lower() in SPECIAL_USERS
        if is_special_user:
            if not text or len(text) > MAX_CHARS:
                continue
        else:
            if REQUIRE_PREFIX and not raw_text.lower().startswith(COMMAND_PREFIX):
                continue
            if text.lower().startswith(COMMAND_PREFIX):
                text = text[len(COMMAND_PREFIX):].lstrip()
            if not text or len(text) > MAX_CHARS:
                continue

        # Enforce a per-user cooldown so spammers cannot flood the queue.
        if not is_special_user and not check_cooldown(user):
            continue

        first = speakers.note_arrival(user)
        event = {"type": "chat", "user": user, "text": text}
        if not audio_enabled:
            # Browser playback speaks in arrival order, so decide the
            # prefix here and hand the page the full line to say.
            event["speak"] = speakers.compose(user, text, first)
            speakers.mark_spoken(user)
        await broadcast(json.dumps(event))

        if audio_enabled:
            enqueue_speech(user, text, first)


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Serve one long-lived SSE client connection on the stream port."""
    peer = writer.get_extra_info("peername")

    # Read the HTTP request so we can enforce the loopback-origin policy.
    try:
        request_data = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=10
        )
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
        close_writer(writer)
        return

    request_text = request_data.decode("utf-8", errors="replace")
    origin = header_origin(request_text)
    host = header_value(request_text, "host")
    fetch_site = header_value(request_text, "sec-fetch-site")
    if (
        not origin_allowed(origin)
        or not host_allowed(host)
        or not fetch_site_allowed(fetch_site, origin)
    ):
        app_log(
            f"Blocked SSE client (origin={origin}, host={host}, fetch-site={fetch_site})",
            level="warn",
        )
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        close_writer(writer)
        return

    header = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/event-stream\r\n"
        "Cache-Control: no-cache\r\n"
        "Connection: keep-alive\r\n"
        "Access-Control-Allow-Origin: *\r\n\r\n"
    )
    writer.write(header.encode("utf-8"))
    await writer.drain()

    connected_clients.add(writer)
    app_log(f"SSE client connected: {peer}")

    try:
        await send_log_history(writer)
        await send_voice_list(writer)
        while True:
            data = await reader.read(1024)
            if not data:
                break
            await asyncio.sleep(0)
    except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
        pass
    finally:
        connected_clients.discard(writer)
        close_writer(writer)
        app_log(f"SSE client disconnected: {peer}")


async def sse_heartbeat() -> None:
    """Keep idle SSE connections alive through proxies and browser networking.

    The interval must stay well under a client's read timeout: the desktop
    shell reads with a 15 s socket timeout, and a 15 s heartbeat made every
    idle connection race that timeout and drop about every other beat (the
    shell reconnected every ~28 s, forever, spamming the log pane).
    """
    while True:
        await asyncio.sleep(5)
        await _write_to_clients(b": keepalive\n\n")


class ThreadedHTTPServer(socketserver.ThreadingTCPServer):
    """One thread per connection; daemon threads never block process exit."""

    allow_reuse_address = True
    daemon_threads = True


def make_http_server(
    host: str = "127.0.0.1", port: int = 0, web_root: Path | str | None = None
) -> ThreadedHTTPServer:
    """Build (but do not start) the web UI server.

    Kept separate from :func:`start_http_server` so tests can bind port 0 and
    drive the real handler without touching the user's configured port.
    """
    root = Path(web_root) if web_root is not None else BUNDLE_DIR

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, format, *args):
            return

        def end_headers(self):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "media-src 'self' blob: data:; "
                "connect-src 'self' http://127.0.0.1:* http://localhost:*; "
                "frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
            )
            super().end_headers()

        def _api_origin_allowed(self) -> bool:
            origin = self.headers.get("Origin") or self.headers.get("Referer")
            site = self.headers.get("Sec-Fetch-Site")
            return origin_allowed(origin) and (
                fetch_site_allowed(site, origin) if origin else fetch_site_allowed(site)
            )

        def _reject_cross_origin(self) -> bool:
            """Send 403 when the request does not come from the local UI."""
            if self._api_origin_allowed():
                return False
            # Windows resets the connection, losing the reply, when a socket is
            # closed with an unread request body.
            self._read_json_body()
            self.send_error(403, "Forbidden")
            return True

        def _reject_bad_host(self) -> bool:
            """Send 403 when the Host header names something other than loopback."""
            if host_allowed(self.headers.get("Host")):
                return False
            self._read_json_body()
            self.send_error(403, "Forbidden")
            return True

        def _send_json(self, data) -> None:
            payload = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _read_json_body(self) -> dict | None:
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                return None
            if length <= 0 or length > 4096:
                return None
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None

        def do_GET(self):
            """Route API requests before delegating static files to the base handler."""
            if self._reject_bad_host():
                return
            parsed = urllib.parse.urlparse(self.path)
            if (
                parsed.path
                in ("/api/tts", "/api/voices", "/api/piper/catalog", "/api/config", "/api/status",
                    "/api/packs", "/api/twitch/status")
                and self._reject_cross_origin()
            ):
                return
            if parsed.path == "/api/tts":
                # Only the browser page plays audio from here.
                if not web_ui_active():
                    self.send_error(404, "Web interface is turned off")
                    return
                self._handle_tts_request(parsed)
                return
            if parsed.path == "/api/voices":
                self._handle_voices_request(parsed)
                return
            if parsed.path == "/api/piper/catalog":
                # Every downloadable Piper voice, for the Options picker.
                try:
                    self._send_json(piper_engine.catalog(log=app_log))
                except Exception as exc:  # noqa: BLE001
                    app_log(f"Failed to list Piper voices: {exc}", level="error")
                    self.send_error(500, "Failed to list Piper voices")
                return
            if parsed.path == "/api/packs":
                # Downloadable engines (Windows exe) and their state.
                self._send_json({"enabled": packs.enabled(), "packs": packs.status()})
                return
            if parsed.path == "/api/status":
                now = time.time()
                recent_error = (
                    ENGINE_STATUS["last_error"] is not None
                    and now - ENGINE_STATUS["last_error_at"] < 60
                )
                if recent_error:
                    status = "error"
                elif ENGINE_STATUS["irc_connected"]:
                    status = "ok"
                elif not ENGINE_STATUS["ever_connected"]:
                    # Still booting (emote/voice lists, first IRC connect):
                    # not an error until something actually fails.
                    status = "starting"
                else:
                    status = "error"
                body = json.dumps(
                    {
                        "status": status,
                        "irc_connected": ENGINE_STATUS["irc_connected"],
                        "last_error": ENGINE_STATUS["last_error"],
                        "uptime": int(now - ENGINE_STATUS["started_at"]),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/config":
                self._handle_config_request()
                return
            if parsed.path == "/api/twitch/status":
                self._send_json(twitch_alerts.status())
                return
            self.path = parsed.path
            if not static_path_allowed(parsed.path):
                self.send_error(404, "Not found")
                return
            if not web_ui_active():
                self.send_error(404, "Web interface is turned off (Options > General)")
                return
            super().do_GET()

        def send_head(self):
            """Serve only the UI files from the bundle directory."""
            if not static_path_allowed(urllib.parse.urlparse(self.path).path):
                self.send_error(404, "Not found")
                return None
            if not web_ui_active():
                self.send_error(404, "Web interface is turned off (Options > General)")
                return None
            return super().send_head()

        def do_POST(self):
            """Handle host-audio control endpoints (voice, mute, volume, skip, config)."""
            if self._reject_bad_host():
                return
            parsed = urllib.parse.urlparse(self.path)
            if (
                parsed.path in ("/api/voice", "/api/control", "/api/config", "/api/packs", "/api/azure",
                                "/api/twitch/login", "/api/twitch/logout", "/api/twitch/test")
                and self._reject_cross_origin()
            ):
                return
            if parsed.path == "/api/voice":
                self._handle_voice_request()
                return
            if parsed.path == "/api/control":
                self._handle_control_request()
                return
            if parsed.path == "/api/config":
                self._handle_config_save()
                return
            if parsed.path == "/api/packs":
                self._handle_packs_request()
                return
            if parsed.path == "/api/azure":
                self._handle_azure_request()
                return
            if parsed.path.startswith("/api/twitch/"):
                self._handle_twitch_request(parsed.path.rsplit("/", 1)[-1])
                return
            self._read_json_body()
            self.send_error(404, "Not found")

        def _handle_packs_request(self):
            """{"install": [ids]}: download engine packs in the background.

            Used by headless installs and the release smoke test; the
            desktop app has its own window for this. GET /api/packs shows
            progress. A newly installed engine is usable right away.
            """
            body = self._read_json_body()
            ids = body.get("install") if isinstance(body, dict) else None
            known = {p["id"] for p in packs.all_packs()}
            if not isinstance(ids, list) or not ids or not set(ids) <= known:
                self.send_error(400, f"Expected {{\"install\": [ids]}}, ids from {sorted(known)}")
                return
            if "piper" in ids or piper_engine.LANGUAGE_PACK in ids:
                piper_engine.unload_all()
                # These run on the same pack.
                for engine in MODEL_ENGINES.values():
                    engine.unload_all()
            packs.install_in_background(list(ids), log=app_log)
            self._send_json({"ok": True})

        def _handle_azure_request(self):
            """Save (after checking it with Azure) or remove the Speech key."""
            body = self._read_json_body()
            if not isinstance(body, dict) or body.get("action") not in ("save", "remove"):
                self.send_error(400, "Expected an action: save or remove")
                return
            if body["action"] == "remove":
                azure_engine.clear_account()
                app_log("Azure Speech key removed")
                self._send_json(azure_engine.status())
                return
            try:
                count = azure_engine.save_account(str(body.get("key") or ""), str(body.get("region") or ""))
            except (azure_engine.AzureError, OSError) as exc:
                self._send_json({**azure_engine.status(), "error": str(exc)})
                return
            app_log(f"Azure Speech key saved: {count} voices in {azure_engine.status()['region']}")
            self._send_json({**azure_engine.status(), "voices": count})

        def _handle_twitch_request(self, action: str):
            """Twitch alerts: login (device code), logout, test (speak a sample)."""
            body = self._read_json_body()
            if action == "login":
                try:
                    self._send_json(twitch_alerts.begin_login_threadsafe())
                except Exception as exc:  # noqa: BLE001 - report to the Options window
                    app_log(f"Twitch sign-in could not start: {exc}", level="warn")
                    self._send_json({"error": str(exc)})
                return
            if action == "logout":
                try:
                    twitch_alerts.logout_threadsafe()
                except Exception as exc:  # noqa: BLE001
                    app_log(f"Twitch sign-out: {exc}", level="warn")
                self._send_json(twitch_alerts.status())
                return
            if action == "test":
                kind = body.get("kind") if isinstance(body, dict) else None
                if kind not in twitch_events.EVENT_TYPES:
                    self.send_error(400, "Unknown alert type")
                    return
                settings = dict(twitch_alerts.settings)
                settings["events"] = {key: True for key in twitch_events.EVENT_TYPES}
                # Try a template from the Options window before saving it.
                template = body.get("template")
                if isinstance(template, str) and template.strip():
                    settings["templates"] = {**settings["templates"], kind: template.strip()}
                alert = twitch_events.format_event(kind, twitch_events.SAMPLE_EVENTS[kind], settings)
                if alert is not None and main_loop and main_loop.is_running():
                    main_loop.call_soon_threadsafe(on_twitch_alert, alert)
                self._send_json({"ok": alert is not None})
                return
            self.send_error(404, "Not found")

        def _handle_voices_request(self, parsed):
            """Voice list as JSON: the active engine's, or ?mode=<one of TTS_MODES>."""
            mode = urllib.parse.parse_qs(parsed.query).get("mode", [TTS_MODE])[0].lower()
            if mode not in TTS_MODES:
                self.send_error(400, f"Unknown TTS mode: {mode}")
                return
            try:
                voices = get_voices_for(mode)
            except Exception as exc:
                app_log(f"Failed to load voices: {exc}", level="error")
                self.send_error(500, "Failed to load voices")
                return
            self._send_json(voices)

        def _handle_config_request(self):
            """Return runtime settings so the browser can adapt to them."""
            self._send_json(
                {
                    "twitch_channel": TWITCH_CHANNEL,
                    "http_port": HTTP_PORT,
                    "stream_port": STREAM_PORT,
                    "tts_voice": server_voice,
                    "active_voice": current_voice(),
                    "system_voice": SYSTEM_VOICE,
                    # How Windows voices are spoken: in-process or PowerShell.
                    "system_backend": "com" if _sapi_direct_ok() else "powershell",
                    "espeak_voice": ESPEAK_VOICE,
                    "espeak_rate": ESPEAK_RATE,
                    "tts_mode": TTS_MODE,
                    "tts_modes": [m for m in TTS_MODES if mode_unsupported(m) is None],
                    "tts_fallback": TTS_FALLBACK,
                    "piper_voice": PIPER_VOICE,
                    "kitten_voice": KITTEN_VOICE,
                    "pocket_voice": POCKET_VOICE,
                    "azure_voice": AZURE_VOICE,
                    # Whether a key is saved and its region, never the key.
                    "azure": azure_engine.status(),
                    "piper_voices": piper_engine.installed_voices(),
                    "command_prefix": COMMAND_PREFIX,
                    "require_prefix": REQUIRE_PREFIX,
                    "special_users": sorted(SPECIAL_USERS),
                    "cooldown_seconds": int(COOLDOWN_SECONDS),
                    "close_to_tray": bool(CONFIG.get("close_to_tray", True)),
                    "ui_theme": str(CONFIG.get("ui_theme", "auto")),
                    "web_ui": WEB_UI_ENABLED,
                    "web_ui_active": web_ui_active(),
                    "max_chars": MAX_CHARS,
                    "announce_first_chatters": speakers.announce,
                    "announce_template": speakers.announce_template,
                    "speak_names": speakers.speak_names,
                    "speak_names_template": speakers.speak_names_template,
                    "multi_chatter_window_seconds": int(speakers.multi_window),
                    "session_chatters": speakers.chatters(),
                    "twitch_events": twitch_alerts.settings,
                    "twitch_client_id": str(CONFIG.get("twitch_client_id") or ""),
                    "audio_enabled": audio_enabled,
                    "audio": {
                        "enabled": AUDIO_ENABLED_BY_DEFAULT,
                        "volume": audio_state["volume"],
                        "muted": audio_state["muted"],
                        "queue_size": QUEUE_SIZE,
                    },
                }
            )

        def _handle_voice_request(self):
            """Set the voice (and optionally the TTS engine mode) for host audio."""
            body = self._read_json_body()
            if not isinstance(body, dict):
                self.send_error(400, "Missing voice parameter")
                return

            mode = str(body.get("mode", TTS_MODE)).lower()
            problem = mode_unsupported(mode)
            if problem:
                self.send_error(400, problem)
                return

            # Only what was picked: while a fallback engine stands in for the
            # saved one, picking a voice must not make the fallback permanent.
            changes = {"tts_mode": mode} if "mode" in body else {}
            if "voice" in body:
                voice = body["voice"].strip() if isinstance(body["voice"], str) else ""
                if not voice:
                    self.send_error(400, "Missing voice parameter")
                    return
                # Before the switch, so the new engine loads this voice
                # instead of loading the old one first.
                set_voice_for(mode, voice)
                changes[VOICE_KEYS[mode]] = voice
            mode_changed = switch_engine(mode)
            if changes:
                remember_choice(changes)

            app_log(f"Host audio: engine={ENGINE_NAMES[TTS_MODE]}, voice={current_voice() or 'default'}")
            if main_loop and main_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    broadcast(json.dumps({"type": "voice", "voice": current_voice(), "mode": TTS_MODE})),
                    main_loop,
                )
                if mode_changed:
                    asyncio.run_coroutine_threadsafe(
                        broadcast(json.dumps({"type": "voices", "voices": get_active_voices()})),
                        main_loop,
                    )
            self._send_json({"voice": current_voice(), "mode": TTS_MODE})

        def _handle_config_save(self):
            """Persist configuration and apply the runtime-only parts immediately."""
            global CONFIG, server_voice, TTS_MODE, TTS_FALLBACK, PIPER_VOICE, SYSTEM_VOICE
            global ESPEAK_VOICE, ESPEAK_RATE
            global TWITCH_CHANNEL, COMMAND_PREFIX, REQUIRE_PREFIX, SPECIAL_USERS
            global COOLDOWN_SECONDS, MAX_CHARS, QUEUE_SIZE, AUDIO_ENABLED_BY_DEFAULT
            global WEB_UI_ENABLED
            body = self._read_json_body()
            if not isinstance(body, dict):
                self.send_error(400, "Invalid config payload")
                return

            merged = latest_config()
            existing_audio = merged.get("audio")
            merged.update(body)

            # Keep audio keys the shell did not send (e.g. "enabled").
            if isinstance(body.get("audio"), dict) and isinstance(existing_audio, dict):
                merged["audio"] = {**existing_audio, **body["audio"]}

            # The channel name is sent to Twitch in an IRC command: keep it
            # to a valid login so a pasted "foo\r\nQUIT" cannot inject lines.
            if "twitch_channel" in merged:
                raw_channel = str(merged["twitch_channel"])
                cleaned = safe_channel(raw_channel)
                if not cleaned:
                    self.send_error(400, "Invalid value for twitch_channel")
                    return
                if cleaned != raw_channel:
                    app_log(
                        f"twitch_channel {raw_channel!r} normalised to {cleaned!r}",
                        level="warn",
                    )
                merged["twitch_channel"] = cleaned

            # Coerce known numeric fields so a bad value can't wedge the app.
            for key in ("http_port", "stream_port", "cooldown_seconds", "max_chars",
                        "multi_chatter_window_seconds"):
                if key in merged:
                    try:
                        merged[key] = int(merged[key])
                    except (TypeError, ValueError):
                        self.send_error(400, f"Invalid value for {key}")
                        return

            if "twitch_events" in merged:
                merged["twitch_events"] = twitch_events.normalize_settings(merged["twitch_events"])
            if "twitch_client_id" in merged:
                merged["twitch_client_id"] = str(merged["twitch_client_id"] or "").strip()

            audio = merged.get("audio")
            if isinstance(audio, dict):
                for key in ("volume", "queue_size"):
                    if key in audio:
                        try:
                            audio[key] = float(audio[key]) if key == "volume" else int(audio[key])
                        except (TypeError, ValueError):
                            self.send_error(400, f"Invalid value for audio.{key}")
                            return

            try:
                with config_write_lock:
                    save_config(merged)
            except OSError as exc:
                app_log(f"Could not save config: {exc}", level="error")
                self.send_error(500, "Could not save config")
                return

            # Keep the in-memory config in sync with the file so that
            # GET /api/config (read back by the shell's Options window)
            # reports what was actually saved, not the boot-time values.
            CONFIG = merged
            TWITCH_CHANNEL = str(merged.get("twitch_channel", TWITCH_CHANNEL))
            COMMAND_PREFIX = str(merged.get("command_prefix", COMMAND_PREFIX))
            REQUIRE_PREFIX = bool(merged.get("require_prefix", REQUIRE_PREFIX))
            SPECIAL_USERS = {
                str(user).lower()
                for user in merged.get("special_users", [])
                if isinstance(user, str)
            }
            COOLDOWN_SECONDS = float(merged.get("cooldown_seconds", COOLDOWN_SECONDS))
            MAX_CHARS = int(merged.get("max_chars", MAX_CHARS))
            apply_chat_reading(merged)
            if "twitch_events" in body or "twitch_client_id" in body:
                try:
                    twitch_alerts.configure_threadsafe(
                        merged["twitch_events"], str(merged.get("twitch_client_id") or "")
                    )
                except RuntimeError:  # engine loop not running (tests): apply directly
                    twitch_alerts.configure(
                        merged["twitch_events"], str(merged.get("twitch_client_id") or "")
                    )
            WEB_UI_ENABLED = bool(merged.get("web_ui", WEB_UI_ENABLED))
            merged_audio = merged.get("audio")
            if isinstance(merged_audio, dict):
                QUEUE_SIZE = max(1, int(merged_audio.get("queue_size", QUEUE_SIZE)))
                AUDIO_ENABLED_BY_DEFAULT = bool(merged_audio.get("enabled", AUDIO_ENABLED_BY_DEFAULT))

            # Settings that can apply without a restart.
            old_mode, old_voice = TTS_MODE, current_voice()
            if isinstance(merged.get("tts_voice"), str) and merged["tts_voice"].strip():
                server_voice = merged["tts_voice"].strip()
            if isinstance(merged.get("system_voice"), str):
                SYSTEM_VOICE = merged["system_voice"].strip()
            if isinstance(merged.get("espeak_voice"), str) and merged["espeak_voice"].strip():
                ESPEAK_VOICE = merged["espeak_voice"].strip()
            ESPEAK_RATE = _espeak_rate(merged)
            new_piper_voice = str(merged.get("piper_voice") or PIPER_VOICE).strip()
            if new_piper_voice != PIPER_VOICE:
                set_voice_for("piper", new_piper_voice)
            for mode in ("kitten", "pocket", "azure"):
                picked = merged.get(VOICE_KEYS[mode])
                if isinstance(picked, str) and picked.strip():
                    set_voice_for(mode, picked.strip())
            if isinstance(merged.get("tts_mode"), str) and not mode_unsupported(merged["tts_mode"].strip()):
                switch_engine(merged["tts_mode"].strip())
            TTS_FALLBACK = bool(merged.get("tts_fallback", TTS_FALLBACK))
            if (TTS_MODE, current_voice()) != (old_mode, old_voice):
                app_log(f"Engine {ENGINE_NAMES[TTS_MODE]}, voice {current_voice() or 'default'} (from saved config)")
                if main_loop and main_loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        broadcast(json.dumps({"type": "voice", "voice": current_voice(), "mode": TTS_MODE})),
                        main_loop,
                    )
                    if TTS_MODE != old_mode:
                        asyncio.run_coroutine_threadsafe(
                            broadcast(json.dumps({"type": "voices", "voices": get_active_voices()})),
                            main_loop,
                        )
            if isinstance(audio, dict):
                if "muted" in audio:
                    set_muted(bool(audio["muted"]))
                if "volume" in audio:
                    audio_state["volume"] = max(0.0, min(1.0, float(audio["volume"])))
                    if audio_player is not None:
                        audio_player.set_volume(audio_state["volume"])

            app_log(f"Configuration saved to {get_config_path()}")
            self._send_json(merged)

        def _handle_control_request(self):
            """Apply mute/volume/skip controls to host audio."""
            body = self._read_json_body()
            if not isinstance(body, dict) or not isinstance(body.get("action"), str):
                self.send_error(400, "Missing action parameter")
                return
            action = body["action"].lower()
            if action == "mute":
                set_muted(True)
            elif action == "unmute":
                set_muted(False)
            elif action == "toggle_mute":
                set_muted(not audio_state["muted"])
            elif action == "volume":
                try:
                    volume = float(body.get("value"))
                except (TypeError, ValueError):
                    self.send_error(400, "Invalid volume value")
                    return
                audio_state["volume"] = max(0.0, min(1.0, volume))
                if audio_player is not None:
                    audio_player.set_volume(audio_state["volume"])
                broadcast_control_state()
            elif action == "skip":
                if audio_player is not None:
                    audio_player.skip()
                app_log("Skipped current message (remote)")
            elif action == "reset_session":
                forgotten = speakers.reset()
                app_log(f"Chat session reset: next message from each of {forgotten} chatters is announced again")
            else:
                self.send_error(400, f"Unknown action: {action}")
                return
            self._send_json(
                {"muted": audio_state["muted"], "volume": audio_state["volume"]}
            )

        def _handle_tts_request(self, parsed):
            """Validate query parameters, synthesize audio, and return MP3 data."""
            params = urllib.parse.parse_qs(parsed.query)
            text = sanitize_chat_text(params.get("text", [""])[0])
            voice = params.get("voice", [""])[0] or current_voice()

            if not text:
                self.send_error(400, "Missing or empty text parameter")
                return

            if len(text) > MAX_CHARS:
                self.send_error(400, "Text too long")
                return

            try:
                future = tts_executor.submit(generate_tts_audio_sync, text, voice)
                audio = future.result(timeout=30)
            except concurrent.futures.TimeoutError:
                app_log("TTS generation timed out", level="warn")
                self.send_error(504, "TTS generation timed out")
                return
            except Exception as exc:
                app_log(f"TTS generation failed: {exc}", level="error")
                self.send_error(500, "TTS generation failed")
                return

            self.send_response(200)
            # The offline engines return WAV, edge-tts and Azure MP3.
            mime = "audio/wav" if audio[:4] == b"RIFF" else "audio/mpeg"
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(audio)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(audio)

    return ThreadedHTTPServer((host, port), Handler)


def start_http_server() -> None:
    """Serve static files and the HTTP endpoints for voices and TTS audio.

    Binds the port before returning and serves on a daemon thread, so
    shutdown() can always find and close the server it started.
    """
    global http_server
    try:
        httpd = make_http_server("127.0.0.1", HTTP_PORT, BUNDLE_DIR)
    except OSError as exc:
        app_log(
            f"Could not start web server on port {HTTP_PORT} ({exc}). "
            "Close any old TTS Engine window and try again.",
            level="error",
        )
        return
    http_server = httpd
    app_log(f"API serving at http://localhost:{HTTP_PORT}")
    if WEB_UI_ENABLED:
        app_log(f"Web interface at http://localhost:{HTTP_PORT}/")
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()


async def main(argv: list[str] | None = None, console: bool = True) -> None:
    """Start the HTTP/SSE services and run the Twitch listener indefinitely.

    ``argv`` defaults to the command line. The desktop app passes ``[]``
    (its own flags are not the engine's) and ``console=False``: there is no
    terminal prompt to read keys from inside the app window.
    """
    global main_loop, audio_enabled, audio_player, speech_queue, resume_watcher

    parser = argparse.ArgumentParser(description="Twitch TTS engine with host audio")
    parser.add_argument(
        "--no-audio",
        action="store_true",
        help="disable host-audio playback; the browser plays audio instead",
    )
    parser.add_argument(
        "--audio",
        action="store_true",
        help="force host-audio playback even when config.json disables it",
    )
    args = parser.parse_args(argv)

    main_loop = asyncio.get_running_loop()
    main_loop.set_exception_handler(quiet_connection_errors)

    app_log("TTS engine starting...")
    engine_stopping.clear()  # a restart in the same process
    load_user_voices()
    start_http_server()
    # Only the active engine is loaded. Piper is not preloaded as a
    # fallback: its model would sit in memory for a failure that may never
    # happen. It still loads on demand if the active engine fails.
    if TTS_MODE == "piper":
        threading.Thread(target=prepare_piper, name="piper-prepare", daemon=True).start()
    elif TTS_MODE in MODEL_ENGINES:
        start_preparing(TTS_MODE)
    await load_third_party_emotes()

    # Host audio is enabled by default; config and CLI flags can override it.
    audio_requested = AUDIO_ENABLED_BY_DEFAULT
    if args.no_audio:
        audio_requested = False
    if args.audio:
        audio_requested = True

    if audio_requested:
        if not AUDIO_IMPORT_OK:
            app_log(
                f"Host audio disabled: {AUDIO_IMPORT_ERROR} - browser mode active",
                level="warn",
            )
        else:
            try:
                player = init_player(
                    volume=audio_state["volume"],
                    muted=audio_state["muted"],
                    queue_size=QUEUE_SIZE,
                    log=lambda message: app_log(message, level="warn"),
                )
            except Exception as exc:
                app_log(f"Could not initialize audio device: {exc}", level="warn")
                player = None
            if player is None:
                app_log(
                    "No audio output available - host audio disabled, browser mode active",
                    level="warn",
                )
            else:
                audio_player = player
                audio_enabled = True
                speech_queue = queue.Queue(maxsize=QUEUE_SIZE)
                app_log("Host audio enabled")
                if console:
                    start_console_controls()
                threading.Thread(
                    target=audio_worker, name="audio-worker", daemon=True
                ).start()

    if not audio_enabled and not WEB_UI_ENABLED:
        app_log(
            f"No host audio: the web interface is on at http://localhost:{HTTP_PORT}/ "
            "so chat can still be heard in a browser",
            level="warn",
        )

    resume_watcher = power_events.ResumeWatcher(on_system_resume)
    resume_watcher.start()

    server = await asyncio.start_server(handle_client, "127.0.0.1", STREAM_PORT)
    app_log(f"Chat stream serving at http://localhost:{STREAM_PORT}")

    async with server:
        await preload_voices()
        await asyncio.gather(
            twitch_listener(),
            twitch_alerts.run(),
            sse_heartbeat(),
            server.serve_forever(),
        )


def shutdown() -> None:
    """Release what main() started: ports, audio device, worker threads.

    Call after main() has returned or been cancelled (its event loop closes
    the SSE port and the Twitch socket). Safe to call more than once. The
    desktop app calls it before restarting the engine in the same process,
    so the next start can bind the same ports.
    """
    global http_server, audio_player, speech_queue, resume_watcher
    if resume_watcher is not None:
        resume_watcher.stop()
        resume_watcher = None
    server, http_server = http_server, None
    if server is not None:
        server.shutdown()  # waits for serve_forever() to return
        server.server_close()
    if speech_queue is not None:
        try:
            speech_queue.put_nowait(None)  # audio_worker exits
        except queue.Full:
            try:
                speech_queue.get_nowait()
                speech_queue.put_nowait(None)
            except (queue.Empty, queue.Full):
                pass
        speech_queue = None
    # Wake an audio worker held by an engine switch, so it exits instead
    # of waiting forever.
    engine_stopping.set()
    engine_ready.set()
    tts_executor.shutdown(wait=False)
    player, audio_player = audio_player, None
    if player is not None:
        player.shutdown()
    # End the helper processes and the SAPI thread: a restart in the same
    # process starts them again on demand.
    piper_engine.unload_all()
    for engine in MODEL_ENGINES.values():
        engine.unload_all()
    if sapi_engine.available():
        sapi_engine.close()


if __name__ == "__main__":
    import signal

    from memtrim import set_process_name

    set_process_name("twitchtts-core")

    if hasattr(signal, "SIGTERM"):
        # terminate()/systemctl stop: same clean shutdown path as Ctrl+C.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        app_log("Process terminated.")
    finally:
        shutdown()
