"""The Stage: a character on stream that viewers can throw things at.

``stage.html`` is an OBS browser source. It shows a small loudspeaker
creature whose mouth moves while the voice is speaking. Viewers throw
tomatoes, eggs and roses at it, from chat (``!tomato``) or from the optional
Twitch Extension panel (``extension/``). Enough tomatoes while it is reading
a chat message and it gives up on that message.

Off by default. When off, nothing here runs: no timer, no connection.

Pieces:

* ``Stage`` holds the rules (cooldowns, booing) and has no I/O. Chat and the
  extension both end up in ``throw`` and ``say``.
* ``StageLink`` is the optional connection to the extension's relay. The app
  dials *out* over one WebSocket, so no port is opened on the PC. Without a
  pairing code it never connects.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
import threading
import time
import urllib.parse
from collections import deque
from typing import Any, Callable

# Item -> does it count as booing?
ITEMS: dict[str, bool] = {"tomato": True, "egg": True, "rose": False}

MAX_LINES = 6
MAX_LINE_CHARS = 80

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "chat_commands": True,
    "side": "right",
    # Tomatoes and eggs during one message before the voice gives up on it.
    # 0 turns booing off.
    "boo_count": 3,
    "boo_line": "Tough crowd.",
    "cooldown_seconds": 1,
    "panel_title": "Throw something at the voice",
    "lines": [
        "Drink some water.",
        "Behind you!",
        "I have been awake for 300 years.",
        "That was on purpose.",
    ],
}

# Everyone together, so a crowd cannot flood OBS or the event stream.
THROWS_PER_SECOND = 10
# Panel lines, everyone together: the voice still has chat to read.
SAY_COOLDOWN_SECONDS = 8.0

RETRY_SECONDS = (2, 5, 15, 30, 60)
HEARTBEAT_SECONDS = 45
CODE_PREFIX = "tts1."
# Close code the relay uses when another copy of the app took over.
CLOSE_REPLACED = 4000


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _text(value: Any, default: str, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else default


def normalize_settings(raw: Any) -> dict:
    """``stage`` from config with every key present and typed."""
    raw = raw if isinstance(raw, dict) else {}
    base = DEFAULT_SETTINGS
    lines = raw.get("lines")
    if isinstance(lines, list):
        lines = [_text(line, "", MAX_LINE_CHARS) for line in lines]
        lines = [line for line in lines if line][:MAX_LINES]
    else:
        lines = list(base["lines"])
    return {
        "enabled": bool(raw.get("enabled", base["enabled"])),
        "chat_commands": bool(raw.get("chat_commands", base["chat_commands"])),
        "side": "left" if raw.get("side") == "left" else "right",
        "boo_count": _clamp_int(raw.get("boo_count"), base["boo_count"], 0, 100),
        "boo_line": _text(raw.get("boo_line"), base["boo_line"], MAX_LINE_CHARS),
        "cooldown_seconds": _clamp_int(
            raw.get("cooldown_seconds"), base["cooldown_seconds"], 0, 600
        ),
        "panel_title": _text(raw.get("panel_title"), base["panel_title"], 60),
        "lines": lines,
    }


def _unit(value: Any) -> float | None:
    """A 0-1 screen position, or None when it is missing or not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(max(0.0, min(1.0, float(value))), 3) if value == value else None


class Stage:
    """The rules. Safe to call from any thread.

    ``emit(event)`` sends an event to the overlay, ``speak(text)`` queues a
    line for the voice, ``skip()`` stops the clip that is playing.
    """

    def __init__(
        self,
        emit: Callable[[dict], None],
        speak: Callable[[str], None],
        skip: Callable[[], None],
        settings: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.emit = emit
        self.speak = speak
        self.skip = skip
        self.clock = clock
        self.settings = normalize_settings(settings)
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._recent: deque[float] = deque(maxlen=THROWS_PER_SECOND)
        self._last_say = float("-inf")
        self._booable = False
        self._boos = 0

    def configure(self, settings: Any) -> None:
        self.settings = normalize_settings(settings)

    # ------------------------------------------------------------- the voice
    def clip_changed(self, playing: bool, protected: bool) -> None:
        """A clip started or ended. ``protected`` clips cannot be booed off:
        alerts (someone's sub or bits) and the stage's own lines."""
        with self._lock:
            self._boos = 0
            self._booable = playing and not protected
        if self.settings["enabled"]:
            self.emit({"event": "voice", "speaking": playing})

    # --------------------------------------------------------------- viewers
    def _cooling_down(self, key: str, now: float) -> bool:
        last = self._last.get(key)
        if last is not None and now - last < self.settings["cooldown_seconds"]:
            return True
        self._last[key] = now
        if len(self._last) > 1000:
            self._last = {k: t for k, t in self._last.items() if now - t < 600}
        return False

    def throw(self, item: str, key: str, name: str = "", x: Any = None, y: Any = None) -> bool:
        """One throw. ``key`` identifies the viewer, ``name`` is shown on
        stream. ``x``/``y`` (0-1) is where it lands; without them it goes for
        the character. False when it was ignored."""
        settings = self.settings
        if not settings["enabled"] or item not in ITEMS:
            return False
        now = self.clock()
        booed_off = False
        with self._lock:
            crowded = len(self._recent) == THROWS_PER_SECOND and now - self._recent[0] < 1.0
            if crowded or self._cooling_down(key, now):
                return False
            self._recent.append(now)
            if ITEMS[item] and self._booable and settings["boo_count"]:
                self._boos += 1
                if self._boos >= settings["boo_count"]:
                    booed_off = True
                    self._booable = False
        event = {"event": "throw", "item": item, "user": name}
        x, y = _unit(x), _unit(y)
        if x is not None and y is not None:
            event.update(x=x, y=y)
        self.emit(event)
        if booed_off:
            self.skip()
            self.emit({"event": "booed", "line": settings["boo_line"]})
            if settings["boo_line"]:
                self.speak(settings["boo_line"])
        return True

    def say(self, index: Any) -> bool:
        """Speak one of the streamer's own panel lines, by position."""
        settings = self.settings
        if not settings["enabled"] or isinstance(index, bool) or not isinstance(index, int):
            return False
        if not 0 <= index < len(settings["lines"]):
            return False
        now = self.clock()
        with self._lock:
            if now - self._last_say < SAY_COOLDOWN_SECONDS:
                return False
            self._last_say = now
        self.speak(settings["lines"][index])
        return True

    def handle_chat(self, user: str, text: str) -> bool:
        """True when a chat line was a stage command, so it is not read out."""
        if not (self.settings["enabled"] and self.settings["chat_commands"]):
            return False
        word = text.split(maxsplit=1)[0].lower() if text.strip() else ""
        if not word.startswith("!") or word[1:] not in ITEMS:
            return False
        self.throw(word[1:], f"chat:{user.lower()}", user)
        return True

    def hello(self) -> dict:
        """What the extension panel shows. The app decides, the panel draws."""
        s = self.settings
        return {
            "t": "hello",
            "v": 1,
            "title": s["panel_title"],
            "lines": s["lines"],
            "items": list(ITEMS),
            "side": s["side"],
            "cooldown": s["cooldown_seconds"],
        }


# ------------------------------------------------------------ extension link


def parse_code(code: str) -> dict:
    """The pairing code from the extension's configuration page.

    Raises ValueError with a message fit for the Options window.
    """
    code = "".join(str(code).split())
    if not code.startswith(CODE_PREFIX):
        raise ValueError("That is not a pairing code")
    body = code[len(CODE_PREFIX):]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        url, channel, key = data["u"], data["c"], data["k"]
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise ValueError("The pairing code is incomplete: copy all of it") from None
    if not all(isinstance(v, str) for v in (url, channel, key)):
        raise ValueError("The pairing code is incomplete: copy all of it")
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme != "https" and not (local and parts.scheme == "http"):
        raise ValueError("The relay address must start with https://")
    if not parts.hostname or not re.fullmatch(r"\d{1,20}", channel):
        raise ValueError("The pairing code is not valid")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", key):
        raise ValueError("The pairing code is not valid")
    return {"url": f"{parts.scheme}://{parts.netloc}", "channel": channel, "key": key}


class StageLink:
    """The WebSocket to the extension's relay, on the engine's event loop.

    The pairing code lives in its own owner-only file, like the Twitch
    token, so the config API never shows it.
    """

    def __init__(self, path: str, stage: Stage, log: Callable[..., None]) -> None:
        self.path = path
        self.stage = stage
        self.log = log
        self.state = "off"
        self.loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._ws = None

    # ---------------------------------------------------------- pairing code
    def _load(self) -> dict | None:
        try:
            with open(self.path, encoding="utf-8") as f:
                return parse_code(json.load(f)["code"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def set_code(self, code: str) -> None:
        """Save a pairing code, or forget it when empty. ValueError if bad."""
        if code.strip():
            parse_code(code)
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"code": "".join(code.split())}, f)
            os.replace(tmp, self.path)
        else:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
        self.refresh()

    def status(self) -> dict:
        return {"linked": self._load() is not None, "state": self.state}

    def refresh(self) -> None:
        """Settings or code changed: reconnect with them. Any thread."""
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self._reconnect)

    def _reconnect(self) -> None:
        self._wake.set()
        if self._ws is not None and not self._ws.closed:
            asyncio.ensure_future(self._ws.close())

    # ------------------------------------------------------------ connection
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        failures = 0
        while True:
            self._wake.clear()
            link = self._load() if self.stage.settings["enabled"] else None
            if link is None:
                self.state = "off"
                await self._wake.wait()
                continue
            self.state = "connecting"
            started = time.monotonic()
            try:
                problem = await self._connect(link)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - offline, relay down: retry
                problem = None
                if self.state != "error":
                    self.log(f"Extension link: {exc or type(exc).__name__}", level="warn")
            if self._wake.is_set():
                failures = 0
                continue
            if problem:
                # Trying again cannot help until the streamer does something.
                self.state = problem
                await self._wake.wait()
                continue
            self.state = "error"
            failures = 0 if time.monotonic() - started > 60 else failures + 1
            try:
                await asyncio.wait_for(
                    self._wake.wait(), RETRY_SECONDS[min(max(failures - 1, 0), len(RETRY_SECONDS) - 1)]
                )
            except asyncio.TimeoutError:
                pass

    async def _connect(self, link: dict) -> str | None:
        """One connection's life. A returned state means: do not retry."""
        import aiohttp

        async with aiohttp.ClientSession() as session:
            try:
                ws = await session.ws_connect(
                    f"{link['url']}/v1/app?c={link['channel']}",
                    headers={"Authorization": f"Bearer {link['key']}"},
                    heartbeat=HEARTBEAT_SECONDS,
                    max_msg_size=4096,
                )
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status == 401:
                    self.log("Extension link: the pairing code is no longer valid. "
                             "Get a new one from the extension's configuration page.",
                             level="warn")
                    return "expired"
                raise
            self._ws = ws
            try:
                if self._wake.is_set():
                    return None  # settings changed while connecting
                await ws.send_json(self.stage.hello())
                self.state = "connected"
                self.log("Extension link connected: viewers can use the panel")
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        self._dispatch(msg.data)
                if ws.close_code == CLOSE_REPLACED:
                    self.log("Extension link: another copy of the app took over", level="warn")
                    return "replaced"
                return None
            finally:
                self._ws = None
                if not ws.closed:
                    await ws.close()

    def _dispatch(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("t") == "throw":
            self.stage.throw(str(msg.get("item")), f"panel:{msg.get('k')}",
                             x=msg.get("x"), y=msg.get("y"))
        elif msg.get("t") == "say":
            self.stage.say(msg.get("line"))
