"""Windows SAPI voices, spoken in-process through COM (comtypes).

The previous path started a PowerShell process for every message, which
loaded the .NET runtime each time: roughly half a second and tens of MB per
chat line. Here one ``SpVoice`` lives on a dedicated thread for the whole
session and renders straight into memory.

Everything degrades to ``available() == False`` off Windows or when
comtypes is missing; app.py then keeps using the PowerShell path.
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import io
import locale
import os
import wave

# SpeechAudioFormatType SAFT22kHz16BitMono, the SAPI default rate.
_FORMAT = 22
_RATE, _WIDTH, _CHANNELS = 22050, 2, 1
# SpeechVoiceSpeakFlags SVSFIsNotXML: speak chat text literally, synchronously.
# Without it a message could carry SAPI XML (<volume>, <rate>, <silence>...).
_SVSF_IS_NOT_XML = 16

_executor: concurrent.futures.ThreadPoolExecutor | None = None
_state: dict = {}  # lives on the SAPI thread only: voice, stream, current voice


def available() -> bool:
    """True on Windows when comtypes can be imported."""
    if os.name != "nt":
        return False
    try:
        return importlib.util.find_spec("comtypes") is not None
    except (ImportError, ValueError):
        return False


def _init_thread() -> None:
    import comtypes

    comtypes.CoInitialize()


def _run(fn, *args, timeout: float = 60.0):
    """Run ``fn`` on the single SAPI thread (COM objects stay on one apartment)."""
    global _executor
    if _executor is None:
        _executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="sapi", initializer=_init_thread
        )
    return _executor.submit(fn, *args).result(timeout=timeout)


def _speaker():
    if "voice" not in _state:
        from comtypes.client import CreateObject

        # dynamic=True: no generated typelib wrappers, which a frozen exe
        # cannot write next to itself.
        _state["voice"] = CreateObject("SAPI.SpVoice", dynamic=True)
        _state["default"] = _state["voice"].Voice  # Windows' default voice
        _state["selected"] = ""
    return _state["voice"]


def _culture(lang_attr: str) -> str:
    """SAPI's Language attribute ("409" or "409;9") to a culture ("en-US")."""
    try:
        lcid = int(lang_attr.split(";")[0], 16)
    except ValueError:
        return ""
    return locale.windows_locale.get(lcid, "").replace("_", "-")


def _tokens():
    tokens = _speaker().GetVoices()
    return [tokens.Item(i) for i in range(tokens.Count)]


def _list() -> list[dict]:
    voices = []
    for token in _tokens():
        name = token.GetAttribute("Name") or token.GetDescription()
        gender = token.GetAttribute("Gender") or ""
        culture = _culture(token.GetAttribute("Language") or "")
        voices.append(
            {
                "name": name,
                "gender": gender,
                "locale": culture,
                "label": f"{name} ({gender}, {culture})",
            }
        )
    return voices


def _select(voice: str) -> None:
    speaker = _speaker()
    if voice == _state["selected"]:
        return
    if not voice:
        speaker.Voice = _state["default"]
    else:
        for token in _tokens():
            if voice in (token.GetAttribute("Name"), token.GetDescription()):
                speaker.Voice = token
                break
        else:
            raise RuntimeError(f"Windows voice not installed: {voice}")
    _state["selected"] = voice


def _speak(text: str, voice: str) -> bytes:
    from comtypes.client import CreateObject

    _select(voice)
    speaker = _speaker()
    fmt = CreateObject("SAPI.SpAudioFormat", dynamic=True)
    fmt.Type = _FORMAT
    stream = CreateObject("SAPI.SpMemoryStream", dynamic=True)
    stream.Format = fmt
    speaker.AudioOutputStream = stream  # a fresh stream per message
    speaker.Speak(text, _SVSF_IS_NOT_XML)
    pcm = bytes(bytearray(stream.GetData()))
    if not pcm:
        raise RuntimeError("Windows SAPI produced no audio")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(_CHANNELS)
        wav.setsampwidth(_WIDTH)
        wav.setframerate(_RATE)
        wav.writeframes(pcm)
    return buf.getvalue()


def list_voices() -> list[dict]:
    """Installed SAPI voices, in the same shape app.py used before."""
    return _run(_list, timeout=20.0)


def synthesize(text: str, voice: str) -> bytes:
    """Speak ``text`` with ``voice`` (empty = Windows default); WAV bytes."""
    return _run(_speak, text, voice or "")


def close() -> None:
    """Release the SAPI voice and its thread when another engine takes over.

    The next ``synthesize`` or ``list_voices`` starts a fresh thread.
    """
    global _executor
    executor, _executor = _executor, None
    if executor is None:
        return
    try:
        # COM objects are released on the thread that created them.
        executor.submit(_state.clear).result(timeout=10.0)
    except Exception:  # noqa: BLE001 - best effort; the thread exits anyway
        pass
    executor.shutdown(wait=False)
