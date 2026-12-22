"""Read Twitch alerts aloud: follows, subs, gift subs, bits, raids, redeems.

Chat is read over anonymous IRC and needs no login. Alerts are not in chat,
so they come from Twitch EventSub over a WebSocket, which needs the
streamer to sign in once. Sign-in uses the OAuth *device code* flow: the
app shows a short code, the streamer enters it at twitch.tv/activate, and
the app receives a token. The app is a Twitch "Public" client, so no client
secret is shipped or needed.

Cost: EventSub over WebSocket is free. Subscriptions to the signed-in
user's own channel cost 0 against Twitch's limit (10), so the seven types
used here fit easily on one connection.

Only the speech is handled here. Alert animations and sounds stay in the
streamer's existing alert box (Streamlabs, StreamElements, Twitch's own) in
OBS. If that alert box also reads messages with its own TTS, turn off
"Read viewer messages" or that event type, so nothing is read twice.

Pieces:

* ``EVENT_TYPES`` and ``format_event`` turn an EventSub payload into the
  line to speak. Pure, no I/O, unit tested.
* ``TokenStore`` keeps the token in ``twitch_auth.json`` in the config
  directory, apart from ``config.json`` so the config API never shows it.
* ``TwitchEvents`` runs on the engine's asyncio loop: device sign-in,
  token refresh, the WebSocket, subscriptions, keepalive and reconnect.

The Twitch hosts can be pointed elsewhere with ``TWITCHTTS_TWITCH_ID_URL``,
``TWITCHTTS_TWITCH_API_URL`` and ``TWITCHTTS_EVENTSUB_URL``, so tests run
against a local fake Twitch.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from announce import spoken_name

# The app's Twitch client ID, from dev.twitch.tv/console (Client Type:
# Public). A client ID is not a secret. Config "twitch_client_id" overrides.
DEFAULT_CLIENT_ID = "bbbjxebjxeztbecrz5cdrthsmo4thr"

ID_URL = os.environ.get("TWITCHTTS_TWITCH_ID_URL", "https://id.twitch.tv").rstrip("/")
API_URL = os.environ.get("TWITCHTTS_TWITCH_API_URL", "https://api.twitch.tv").rstrip("/")
EVENTSUB_URL = os.environ.get("TWITCHTTS_EVENTSUB_URL", "wss://eventsub.wss.twitch.tv/ws")

KEEPALIVE_SECONDS = 30
RETRY_SECONDS = (2, 5, 15, 30, 60)
HTTP_TIMEOUT = 15


@dataclass(frozen=True)
class EventType:
    label: str
    subscription: str
    version: str
    scope: str | None
    template: str
    has_message: bool = False


# Key -> how to subscribe and what to say. The keys are the config names.
EVENT_TYPES: dict[str, EventType] = {
    "follow": EventType(
        "Follows", "channel.follow", "2", "moderator:read:followers",
        "{user} just followed!",
    ),
    "sub": EventType(
        "New subs", "channel.subscribe", "1", "channel:read:subscriptions",
        "{user} just subscribed!",
    ),
    "resub": EventType(
        "Resubs (with message)", "channel.subscription.message", "1",
        "channel:read:subscriptions",
        "{user} resubscribed for {months} months!", has_message=True,
    ),
    "gift": EventType(
        "Gift subs", "channel.subscription.gift", "1", "channel:read:subscriptions",
        "{user} gifted {subs}!",
    ),
    "cheer": EventType(
        "Bits (cheers)", "channel.cheer", "1", "bits:read",
        "{user} cheered {bits} bits!", has_message=True,
    ),
    "raid": EventType(
        "Raids", "channel.raid", "1", None,
        "{user} is raiding with {viewers} viewers!",
    ),
    "redeem": EventType(
        "Channel point redeems", "channel.channel_points_custom_reward_redemption.add",
        "1", "channel:read:redemptions",
        "{user} redeemed {reward}!", has_message=True,
    ),
}

SUBSCRIPTION_TO_KEY = {spec.subscription: key for key, spec in EVENT_TYPES.items()}

# Asked for once at sign-in, so turning an event on later needs no new login.
SCOPES = sorted({spec.scope for spec in EVENT_TYPES.values() if spec.scope})

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "events": {key: True for key in EVENT_TYPES},
    "read_messages": True,
    "min_bits": 1,
    "templates": {},
}

# A cheer's message carries the cheermotes that spent the bits
# ("Cheer100 PogChamp100 great stream"). Reading them is noise.
_CHEERMOTE = re.compile(r"(?<!\S)[A-Za-z][A-Za-z_]*\d+(?!\S)")


def normalize_settings(raw: Any) -> dict:
    """``twitch_events`` from config with every key present and typed."""
    raw = raw if isinstance(raw, dict) else {}
    events = raw.get("events") if isinstance(raw.get("events"), dict) else {}
    templates = raw.get("templates") if isinstance(raw.get("templates"), dict) else {}
    try:
        min_bits = max(1, int(raw.get("min_bits", 1)))
    except (TypeError, ValueError):
        min_bits = 1
    return {
        "enabled": bool(raw.get("enabled", False)),
        "events": {key: bool(events.get(key, True)) for key in EVENT_TYPES},
        "read_messages": bool(raw.get("read_messages", True)),
        "min_bits": min_bits,
        "templates": {
            key: str(templates[key]).strip()
            for key in EVENT_TYPES
            if isinstance(templates.get(key), str) and str(templates[key]).strip()
        },
    }


def template_for(settings: dict, key: str) -> str:
    return settings.get("templates", {}).get(key) or EVENT_TYPES[key].template


def fill(template: str, values: dict[str, str]) -> str:
    """Plain replace of ``{name}`` fields: other braces are left alone."""
    text = template
    for name, value in values.items():
        text = text.replace("{" + name + "}", value)
    return " ".join(text.split())


def strip_cheermotes(text: str) -> str:
    return " ".join(_CHEERMOTE.sub(" ", text or "").split())


@dataclass(frozen=True)
class Alert:
    kind: str
    user: str  # display name, for the log and now-playing
    line: str  # the filled template
    message: str = ""  # the viewer's own words, if any (raw, not sanitized)


def _name(event: dict, prefix: str = "") -> str:
    return str(event.get(f"{prefix}user_name") or event.get(f"{prefix}user_login") or "someone")


def format_event(key: str, event: dict, settings: dict) -> Alert | None:
    """The alert to speak for one EventSub event, or None to stay quiet."""
    if key not in EVENT_TYPES or not settings["events"].get(key, False):
        return None
    values: dict[str, str] = {}
    message = ""
    anonymous = bool(event.get("is_anonymous"))

    if key == "sub":
        # A gifted sub also arrives as channel.subscription.gift, once for
        # the whole gift: read that one, not one line per recipient.
        if event.get("is_gift"):
            return None
        user = _name(event)
    elif key == "resub":
        user = _name(event)
        values["months"] = str(event.get("cumulative_months") or event.get("duration_months") or 1)
        msg = event.get("message")
        message = str(msg.get("text") or "") if isinstance(msg, dict) else ""
    elif key == "gift":
        user = "An anonymous gifter" if anonymous else _name(event)
        try:
            total = int(event.get("total") or 1)
        except (TypeError, ValueError):
            total = 1
        values["count"] = str(total)
        values["subs"] = "a sub" if total == 1 else f"{total} subs"
    elif key == "cheer":
        try:
            bits = int(event.get("bits") or 0)
        except (TypeError, ValueError):
            bits = 0
        if bits < settings.get("min_bits", 1):
            return None
        user = "Anonymous" if anonymous else _name(event)
        values["bits"] = str(bits)
        message = strip_cheermotes(str(event.get("message") or ""))
    elif key == "raid":
        user = _name(event, "from_broadcaster_")
        values["viewers"] = str(event.get("viewers") or 0)
    elif key == "redeem":
        user = _name(event)
        reward = event.get("reward") if isinstance(event.get("reward"), dict) else {}
        values["reward"] = str(reward.get("title") or "a reward")
        message = str(event.get("user_input") or "")
    else:  # follow
        user = _name(event)

    values["user"] = spoken_name(user) if user not in ("Anonymous", "An anonymous gifter") else user
    line = fill(template_for(settings, key), values)
    if not settings.get("read_messages", True):
        message = ""
    return Alert(key, user, line, message.strip())


def skip_reason(key: str, event: dict, settings: dict) -> str:
    """Why ``format_event`` stayed quiet, in words for the log."""
    if not settings["events"].get(key, False):
        return "turned off in Options"
    if key == "sub" and event.get("is_gift"):
        return "a gifted sub, read once with the gift"
    if key == "cheer":
        return f"fewer bits than the minimum ({settings.get('min_bits', 1)})"
    return "nothing to say"


# Made-up events for the Options window's "Test" button.
SAMPLE_EVENTS: dict[str, dict] = {
    "follow": {"user_name": "test_follower"},
    "sub": {"user_name": "test_subscriber", "tier": "1000", "is_gift": False},
    "resub": {"user_name": "test_subscriber", "cumulative_months": 12,
              "message": {"text": "a whole year already, love the streams"}},
    "gift": {"user_name": "test_gifter", "total": 5, "is_anonymous": False},
    "cheer": {"user_name": "test_cheerer", "bits": 100, "is_anonymous": False,
              "message": "Cheer100 this one is for the snacks"},
    "raid": {"from_broadcaster_user_name": "test_raider", "viewers": 42},
    "redeem": {"user_name": "test_viewer", "reward": {"title": "Hydrate"},
               "user_input": "drink some water"},
}


# ---------------------------------------------------------------- token store


class TokenStore:
    """The signed-in user's token, in its own file (never in config.json)."""

    def __init__(self, path: str) -> None:
        self.path = path

    def load(self) -> dict | None:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not data.get("access_token"):
            return None
        return data

    def save(self, data: dict) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        # Owner-only on POSIX: the token can read this channel's alerts.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass


class TwitchError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status} {message}".strip())
        self.status = status
        self.message = message


# ---------------------------------------------------------------- the client


class TwitchEvents:
    """Sign-in plus the EventSub WebSocket, on the engine's event loop.

    ``on_alert(alert)`` is called on the loop for every alert to speak.
    ``log(message, level)`` reports progress. Thread-safe entry points
    (``*_threadsafe``) are for the HTTP server's threads.
    """

    def __init__(
        self,
        store: TokenStore,
        on_alert: Callable[[Alert], None],
        log: Callable[..., None],
        client_id: str = "",
        settings: dict | None = None,
    ) -> None:
        self.store = store
        self.on_alert = on_alert
        self.log = log
        self.client_id = client_id or DEFAULT_CLIENT_ID
        self.settings = normalize_settings(settings)
        self.state = "off"
        self.last_error = ""
        self.login: dict | None = None  # pending device code for the UI
        self.loop: asyncio.AbstractEventLoop | None = None
        self._session = None
        self._ws = None
        self._wake: asyncio.Event | None = None
        self._login_task: asyncio.Task | None = None
        self._seen_ids: deque[str] = deque(maxlen=500)
        self._subscribed: list[str] = []
        # What to show when alerts go quiet: alert types Twitch refused,
        # when this connection started, and the last event Twitch sent.
        self._problems: dict[str, str] = {}
        self.connected_at = 0.0
        self.last_event: dict | None = None

    # ---------------------------------------------------------- public state
    def status(self) -> dict:
        token = self.store.load()
        login = self.login
        if login and time.time() > login["expires_at"]:
            login = None
        return {
            "enabled": self.settings["enabled"],
            "state": self.state,
            "signed_in": bool(token),
            "login": (token or {}).get("login", ""),
            "client_id_set": bool(self.client_id),
            "subscribed": list(self._subscribed),
            "problems": dict(self._problems),
            "connected_at": self.connected_at if self.state == "connected" else 0,
            "last_event": dict(self.last_event) if self.last_event else None,
            "last_error": self.last_error,
            "pending": (
                {
                    "user_code": login["user_code"],
                    "verification_uri": login["verification_uri"],
                    "expires_in": int(login["expires_at"] - time.time()),
                }
                if login
                else None
            ),
        }

    def subscribed_now(self) -> list[str]:
        """Alert types live right now (empty unless connected)."""
        return list(self._subscribed) if self.state == "connected" else []

    # ----------------------------------------------------- thread-safe calls
    def _call(self, coro_fn, timeout: float = HTTP_TIMEOUT + 5):
        if self.loop is None or not self.loop.is_running():
            raise RuntimeError("engine is not running")
        future = asyncio.run_coroutine_threadsafe(coro_fn(), self.loop)
        return future.result(timeout=timeout)

    def configure_threadsafe(self, settings: Any, client_id: str | None = None) -> None:
        async def apply() -> None:
            self.configure(settings, client_id)

        self._call(apply)

    def begin_login_threadsafe(self) -> dict:
        return self._call(self.begin_login)

    def logout_threadsafe(self) -> None:
        self._call(self.logout)

    # ----------------------------------------------------------- loop side
    def configure(self, settings: Any, client_id: str | None = None) -> None:
        """New settings: reconnect so the subscriptions follow them."""
        new = normalize_settings(settings)
        if client_id is not None:
            client_id = client_id.strip() or DEFAULT_CLIENT_ID
        changed_subs = (
            new["enabled"] != self.settings["enabled"]
            or new["events"] != self.settings["events"]
            or (client_id is not None and client_id != self.client_id)
        )
        self.settings = new
        if client_id is not None:
            self.client_id = client_id
        if changed_subs:
            self._restart_connection()

    def _restart_connection(self) -> None:
        if self._ws is not None and not self._ws.closed:
            asyncio.ensure_future(self._ws.close())
        if self._wake is not None:
            self._wake.set()

    async def _http(self):
        if self._session is None or self._session.closed:
            import aiohttp

            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
            )
        return self._session

    async def _request(self, method: str, url: str, **kwargs) -> dict:
        session = await self._http()
        async with session.request(method, url, **kwargs) as resp:
            text = await resp.text()
            try:
                data = json.loads(text) if text else {}
            except json.JSONDecodeError:
                data = {"message": text[:200]}
            if resp.status >= 400:
                message = data.get("message") or data.get("error") or resp.reason or ""
                raise TwitchError(resp.status, str(message))
            return data if isinstance(data, dict) else {"data": data}

    async def begin_login(self) -> dict:
        """Ask Twitch for a device code; poll for the token in the background."""
        if not self.client_id:
            raise TwitchError(0, "No Twitch client ID is set (config: twitch_client_id)")
        data = await self._request(
            "POST", f"{ID_URL}/oauth2/device",
            data={"client_id": self.client_id, "scopes": " ".join(SCOPES)},
        )
        self.login = {
            "device_code": data["device_code"],
            "user_code": data["user_code"],
            "verification_uri": data.get("verification_uri") or "https://www.twitch.tv/activate",
            "interval": max(1, int(data.get("interval") or 5)),
            "expires_at": time.time() + int(data.get("expires_in") or 1800),
        }
        if self._login_task is not None and not self._login_task.done():
            self._login_task.cancel()
        self._login_task = asyncio.ensure_future(self._poll_login(self.login))
        self.log(f"Twitch sign-in: enter code {self.login['user_code']} at "
                 f"{self.login['verification_uri']}")
        return {
            "user_code": self.login["user_code"],
            "verification_uri": self.login["verification_uri"],
            "expires_in": int(self.login["expires_at"] - time.time()),
        }

    async def _poll_login(self, login: dict) -> None:
        interval = login["interval"]
        while time.time() < login["expires_at"]:
            await asyncio.sleep(interval)
            try:
                token = await self._request(
                    "POST", f"{ID_URL}/oauth2/token",
                    data={
                        "client_id": self.client_id,
                        "scopes": " ".join(SCOPES),
                        "device_code": login["device_code"],
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    },
                )
            except TwitchError as exc:
                if "pending" in exc.message:
                    continue
                if "slow_down" in exc.message:
                    interval += 5
                    continue
                self.last_error = f"Sign-in failed: {exc.message or exc.status}"
                self.log(self.last_error, level="warn")
                break
            except Exception as exc:  # network blip: keep polling
                self.log(f"Twitch sign-in: {exc}", level="warn")
                continue
            await self._store_token(token)
            break
        if self.login is login:
            self.login = None

    async def _store_token(self, token: dict, restart: bool = True) -> dict:
        info = await self._validate(token["access_token"])
        saved = {
            "access_token": token["access_token"],
            "refresh_token": token.get("refresh_token", ""),
            "user_id": info["user_id"],
            "login": info["login"],
            "scopes": info.get("scopes") or token.get("scope") or [],
            "client_id": self.client_id,
        }
        self.store.save(saved)
        self.last_error = ""
        if restart:
            self.log(f"Signed in to Twitch as {saved['login']}")
            self._restart_connection()
        return saved

    async def _validate(self, access_token: str) -> dict:
        return await self._request(
            "GET", f"{ID_URL}/oauth2/validate",
            headers={"Authorization": f"OAuth {access_token}"},
        )

    async def _refresh(self, saved: dict) -> dict | None:
        """New access token from the one-time refresh token, or None."""
        if not saved.get("refresh_token"):
            return None
        try:
            token = await self._request(
                "POST", f"{ID_URL}/oauth2/token",
                data={
                    "client_id": self.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": saved["refresh_token"],
                },
            )
        except TwitchError as exc:
            if exc.status in (400, 401):
                return None
            raise
        return await self._store_token(token, restart=False)

    async def _usable_token(self) -> dict | None:
        """The stored token, checked and refreshed. None means sign in again."""
        saved = self.store.load()
        if not saved:
            return None
        if saved.get("client_id") and saved["client_id"] != self.client_id:
            return None  # issued to another app: useless here
        try:
            info = await self._validate(saved["access_token"])
            saved["user_id"] = info.get("user_id", saved.get("user_id"))
            saved["login"] = info.get("login", saved.get("login"))
            return saved
        except TwitchError as exc:
            if exc.status != 401:
                raise
        refreshed = await self._refresh(saved)
        if refreshed is None:
            self.store.clear()
            self.last_error = "Twitch sign-in expired: sign in again"
            self.log(self.last_error, level="warn")
        return refreshed

    async def logout(self) -> None:
        saved = self.store.load()
        self.store.clear()
        self.login = None
        if saved and self.client_id:
            try:
                await self._request(
                    "POST", f"{ID_URL}/oauth2/revoke",
                    data={"client_id": self.client_id, "token": saved["access_token"]},
                )
            except Exception:  # signed out locally either way
                pass
        self.log("Signed out of Twitch")
        self._restart_connection()

    async def _subscribe(self, token: dict, session_id: str) -> list[str]:
        user_id = token["user_id"]
        done: list[str] = []
        self._problems = {}
        for key, spec in EVENT_TYPES.items():
            if not self.settings["events"].get(key):
                continue
            if spec.scope and spec.scope not in token.get("scopes", []):
                self._problems[key] = f"needs the {spec.scope} permission: sign out and in again"
                self.log(f"Twitch alerts: {spec.label} need the {spec.scope} "
                         "permission: sign in again", level="warn")
                continue
            if key == "raid":
                condition = {"to_broadcaster_user_id": user_id}
            elif key == "follow":
                condition = {"broadcaster_user_id": user_id, "moderator_user_id": user_id}
            else:
                condition = {"broadcaster_user_id": user_id}
            try:
                await self._request(
                    "POST", f"{API_URL}/helix/eventsub/subscriptions",
                    headers={
                        "Client-Id": self.client_id,
                        "Authorization": f"Bearer {token['access_token']}",
                    },
                    json={
                        "type": spec.subscription,
                        "version": spec.version,
                        "condition": condition,
                        "transport": {"method": "websocket", "session_id": session_id},
                    },
                )
            except TwitchError as exc:
                if exc.status == 409:  # already there
                    done.append(key)
                    continue
                self._problems[key] = f"Twitch said {exc}"
                self.log(f"Twitch alerts: could not subscribe to {spec.label}: {exc}",
                         level="warn")
                continue
            done.append(key)
        return done

    async def run(self) -> None:
        """Keep the EventSub connection up while alerts are on and signed in."""
        self.loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        failures = 0
        try:
            while True:
                self._wake.clear()
                if not self.settings["enabled"]:
                    self.state = "off"
                    self._subscribed = []
                    await self._wake.wait()
                    continue
                try:
                    token = await self._usable_token()
                except Exception as exc:
                    token = None
                    self.state = "error"
                    self.last_error = f"Twitch: {exc}"
                    await self._sleep_or_wake(RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)])
                    failures += 1
                    continue
                if token is None:
                    self.state = "signed_out"
                    self._subscribed = []
                    await self._wake.wait()
                    continue
                self.state = "connecting"
                try:
                    clean = await self._connect(token)
                    failures = 0 if clean else failures + 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    self.state = "error"
                    self.last_error = f"Twitch alerts connection: {exc or type(exc).__name__}"
                    self.log(self.last_error, level="warn")
                self._subscribed = []
                if self._wake.is_set():
                    continue
                await self._sleep_or_wake(RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)])
        finally:
            if self._login_task is not None:
                self._login_task.cancel()
            if self._session is not None:
                await self._session.close()
                self._session = None

    async def _sleep_or_wake(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _open(self, url: str):
        session = await self._http()
        ws = await session.ws_connect(url, heartbeat=None, autoping=True)
        welcome = await self._receive(ws, KEEPALIVE_SECONDS + 10)
        if welcome is None or welcome["metadata"].get("message_type") != "session_welcome":
            await ws.close()
            raise ConnectionError("no welcome from EventSub")
        session_info = welcome["payload"]["session"]
        timeout = int(session_info.get("keepalive_timeout_seconds") or KEEPALIVE_SECONDS)
        return ws, session_info["id"], timeout

    async def _receive(self, ws, timeout: float) -> dict | None:
        import aiohttp

        msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
        if msg.type == aiohttp.WSMsgType.TEXT:
            return json.loads(msg.data)
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
            return None
        return {"metadata": {"message_type": "ignored"}, "payload": {}}

    async def _connect(self, token: dict) -> bool:
        """One connection's life. True if it ended because it was asked to."""
        sep = "&" if "?" in EVENTSUB_URL else "?"
        ws, session_id, keepalive = await self._open(
            f"{EVENTSUB_URL}{sep}keepalive_timeout_seconds={KEEPALIVE_SECONDS}"
        )
        self._ws = ws
        try:
            self._subscribed = await self._subscribe(token, session_id)
            if not self._subscribed:
                raise ConnectionError("no alert type could be subscribed")
            self.state = "connected"
            self.connected_at = time.time()
            self.last_error = ""
            labels = ", ".join(EVENT_TYPES[k].label.lower() for k in self._subscribed)
            self.log(f"Twitch alerts on for {token['login']}: {labels}")
            while True:
                try:
                    # Twitch sends a keepalive when nothing else happened:
                    # silence for longer than that means the link is dead.
                    message = await self._receive(self._ws, keepalive + 10)
                except asyncio.TimeoutError:
                    raise ConnectionError("EventSub keepalive missed")
                if message is None:
                    if self._wake.is_set():
                        return True
                    code = self._ws.close_code
                    raise ConnectionError(f"EventSub closed the connection ({code})")
                kind = message["metadata"].get("message_type")
                if kind == "notification":
                    self._dispatch(message)
                elif kind == "session_reconnect":
                    url = message["payload"]["session"]["reconnect_url"]
                    new_ws, _sid, keepalive = await self._open(url)
                    old, self._ws = self._ws, new_ws
                    await old.close()
                elif kind == "revocation":
                    sub = message["payload"].get("subscription", {})
                    self.log(f"Twitch stopped {sub.get('type')} alerts: {sub.get('status')}",
                             level="warn")
        finally:
            ws_now, self._ws = self._ws, None
            if ws_now is not None and not ws_now.closed:
                await ws_now.close()
            if ws is not ws_now and not ws.closed:
                await ws.close()

    def _dispatch(self, message: dict) -> None:
        message_id = message["metadata"].get("message_id")
        if message_id:
            if message_id in self._seen_ids:
                return  # Twitch may deliver an event twice
            self._seen_ids.append(message_id)
        sub_type = message["metadata"].get("subscription_type") or \
            message["payload"].get("subscription", {}).get("type")
        key = SUBSCRIPTION_TO_KEY.get(sub_type)
        event = message["payload"].get("event") or {}
        if key is None:
            return
        alert = format_event(key, event, self.settings)
        label = EVENT_TYPES[key].label.lower()
        if alert is None:
            why = skip_reason(key, event, self.settings)
            self.last_event = {"kind": key, "at": time.time(), "read": False, "why": why}
            self.log(f"Twitch sent {label}; not read: {why}")
            return
        self.last_event = {"kind": key, "at": time.time(), "read": True, "why": ""}
        self.on_alert(alert)
