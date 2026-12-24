"""Cloud TTS with the user's own Azure Speech resource.

Plain REST calls (standard library only), so the engine costs no memory
beyond its voice list. The free tier (F0) covers 500,000 characters a month.

The key and region live in ``azure_speech.json`` next to ``config.json``,
never in ``config.json`` itself, and nothing here logs the key or hands it
back: ``status()`` only says whether one is saved. The key is sent to
``<region>.tts.speech.microsoft.com`` and nowhere else; redirects are
refused so it cannot be forwarded.

Voices are listed by the service for the key's region. A voice that offers
speaking styles also appears once per style, as ``<voice>#<style>``
(``en-US-JennyNeural#whispering``).
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from config import get_config_dir

DEFAULT_VOICE = "en-US-JennyNeural"
OUTPUT_FORMAT = "audio-24khz-48kbitrate-mono-mp3"
TIMEOUT = 15.0
# The styles worth having in chat; the service lists many more, such as
# "customerservice" and "newscast".
STYLES = (
    "whispering", "shouting", "excited", "cheerful", "friendly", "hopeful",
    "angry", "sad", "terrified", "unfriendly",
)

_REGION = re.compile(r"[a-z][a-z0-9]{2,39}")
_KEY = re.compile(r"[A-Za-z0-9]{20,200}")
_VOICE = re.compile(r"([a-z]{2,3}(?:-[A-Za-z0-9]+)+Neural)(?:#([a-z][a-z-]*))?")

_lock = threading.Lock()
_voices: list[dict] | None = None


class AzureError(RuntimeError):
    """A request Azure refused, worded for the user."""


# ------------------------------------------------------------------- account
def account_path() -> Path:
    return Path(get_config_dir()) / "azure_speech.json"


def normalize_region(region: str) -> str:
    """``Sweden Central`` and ``swedencentral`` are the same region."""
    return re.sub(r"[\s_-]+", "", str(region)).lower()


def _account() -> tuple[str, str] | None:
    try:
        data = json.loads(account_path().read_text(encoding="utf-8"))
        key, region = data["key"], data["region"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(key, str) or not isinstance(region, str):
        return None
    if not _KEY.fullmatch(key) or not _REGION.fullmatch(region):
        return None
    return key, region


def configured() -> bool:
    return _account() is not None


def status() -> dict:
    """What the window may show. Never the key."""
    account = _account()
    return {"key_set": account is not None, "region": account[1] if account else ""}


def save_account(key: str, region: str) -> int:
    """Check a key and region with Azure, then save them.

    An empty ``key`` keeps the saved one, to change only the region.
    Returns how many voices the region offers. Nothing is saved when Azure
    refuses the key.
    """
    global _voices
    key, region = str(key).strip(), normalize_region(region)
    if not key and (saved := _account()):
        key = saved[0]
    if not _KEY.fullmatch(key):
        raise AzureError("That does not look like an Azure key. Copy KEY 1 from the resource's Keys page.")
    if not _REGION.fullmatch(region):
        raise AzureError("Enter the region of the Speech resource, for example swedencentral.")
    voices = _fetch_voices(key, region)
    path = account_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    # Owner-only on POSIX: anyone with the key can spend its quota.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"key": key, "region": region}, f)
    os.replace(tmp, path)
    with _lock:
        _voices = voices
    return sum("#" not in v["name"] for v in voices)


def clear_account() -> None:
    global _voices
    account_path().unlink(missing_ok=True)
    with _lock:
        _voices = None


# ------------------------------------------------------------------ requests
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _url(region: str, path: str) -> str:
    return f"https://{region}.tts.speech.microsoft.com/cognitiveservices/{path}"


def _request(key: str, region: str, path: str, body: bytes | None = None) -> bytes:
    headers = {"Ocp-Apim-Subscription-Key": key, "User-Agent": "twitchTTS"}
    if body is not None:
        headers["Content-Type"] = "application/ssml+xml"
        headers["X-Microsoft-OutputFormat"] = OUTPUT_FORMAT
    request = urllib.request.Request(_url(region, path), data=body, headers=headers)
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise AzureError(_explain(exc.code, region)) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise AzureError(f"Could not reach Azure in region {region}: {reason}") from None


def _explain(code: int, region: str) -> str:
    if code in (401, 403):
        return f"Azure refused the key for region {region}. Check that both come from the same Speech resource."
    if code == 429:
        return "Azure is over its limit: too many messages at once, or this month's free characters are used up."
    if code == 400:
        return "Azure did not accept this voice or text."
    return f"Azure answered with error {code}."


# -------------------------------------------------------------------- voices
def _fetch_voices(key: str, region: str) -> list[dict]:
    try:
        listed = json.loads(_request(key, region, "voices/list"))
    except ValueError:
        raise AzureError("Azure sent a voice list this app cannot read.") from None
    return _voice_entries(listed if isinstance(listed, list) else [])


def _voice_entries(listed: list) -> list[dict]:
    """The service's list in the app's format, plus one entry per style."""
    entries = []
    for voice in listed:
        # Names with a colon are the HD voices, billed apart from the free tier.
        name = str(voice.get("ShortName", "")) if isinstance(voice, dict) else ""
        if not _VOICE.fullmatch(name):
            continue
        shown, gender = str(voice.get("DisplayName") or name), str(voice.get("Gender", ""))
        locale = str(voice.get("Locale", ""))
        offered = voice.get("StyleList") or []
        for style in ("", *(s for s in STYLES if s in offered)):
            entries.append({
                "name": f"{name}#{style}" if style else name,
                "gender": gender, "locale": locale,
                "label": f"{shown}{', ' + style if style else ''} ({gender}, {locale})",
            })
    # English first, as chat mostly is; otherwise the service's order.
    entries.sort(key=lambda v: not v["locale"].startswith("en-"))
    return entries


def list_voices() -> list[dict]:
    """The region's voices, fetched once. Empty without a key."""
    global _voices
    with _lock:
        if _voices is not None:
            return _voices
    account = _account()
    if account is None:
        return []
    voices = _fetch_voices(*account)
    with _lock:
        _voices = voices
    return voices


def forget_voices() -> None:
    global _voices
    with _lock:
        _voices = None


# -------------------------------------------------------------------- speech
def build_ssml(text: str, voice: str) -> bytes:
    match = _VOICE.fullmatch(voice)
    if match is None:
        raise AzureError(f"Not an Azure voice: {voice}")
    name, style = match.groups()
    # Control characters are not allowed in XML, even escaped.
    spoken = escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]", " ", text))
    if style:
        spoken = f"<mstts:express-as style={quoteattr(style)}>{spoken}</mstts:express-as>"
    return (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
        'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="en-US">'
        f"<voice name={quoteattr(name)}>{spoken}</voice></speak>"
    ).encode()


def synthesize(text: str, voice: str) -> bytes:
    """Speak ``text`` and return MP3 bytes."""
    account = _account()
    if account is None:
        raise AzureError("no Azure key saved (Options > Voice)")
    audio = _request(*account, "v1", build_ssml(text, voice))
    if not audio:
        raise AzureError("Azure returned no audio")
    return audio
