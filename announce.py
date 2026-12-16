"""Decide what to say before a chat message: join announcements and names.

Two features, both driven by ``SpeakerTracker``:

* **First-chatter announce**: the first message a user sends in this session
  (since the engine started, or since the last reset) is prefixed with the
  announce template, e.g. "godlikesac joined the chat and says: ...".
* **Speak names**: with ``speak_names = "auto"`` the name is read only while
  two or more different users have chatted within the multi-chatter window,
  and only when the speaker changes from the last message that was spoken.
  ``"always"`` names every message, ``"off"`` never names.

The tracker is pure (no I/O) and takes an injectable clock, so it can be
unit tested without Twitch or audio.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Callable

SPEAK_NAMES_MODES = ("off", "auto", "always")
DEFAULT_ANNOUNCE_TEMPLATE = "{user} joined the chat and says:"
DEFAULT_SPEAK_NAMES_TEMPLATE = "{user} says:"
DEFAULT_MULTI_WINDOW = 90.0

_TRAILING_DIGITS = re.compile(r"\d+$")


def spoken_name(user: str) -> str:
    """Make a Twitch login easier to listen to.

    Underscores become spaces and a trailing run of digits is dropped, so
    ``xx_dexter_420`` is read as "xx dexter". A name made only of digits
    is kept as it is.
    """
    name = " ".join(user.replace("_", " ").split())
    trimmed = _TRAILING_DIGITS.sub("", name).strip()
    return trimmed or name or user


def fill_template(template: str, user: str) -> str:
    """Put the spoken name into ``template``. Plain replace: braces are safe."""
    return template.replace("{user}", spoken_name(user)).strip()


class SpeakerTracker:
    """Session memory of who has chatted and who was spoken last."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._last_arrival: dict[str, float] = {}
        self._last_spoken: str | None = None
        self.announce = True
        self.announce_template = DEFAULT_ANNOUNCE_TEMPLATE
        self.speak_names = "auto"
        self.speak_names_template = DEFAULT_SPEAK_NAMES_TEMPLATE
        self.multi_window = DEFAULT_MULTI_WINDOW

    def configure(
        self,
        announce: bool | None = None,
        announce_template: str | None = None,
        speak_names: str | None = None,
        speak_names_template: str | None = None,
        multi_window: float | None = None,
    ) -> None:
        """Apply settings; bad or empty values fall back to the defaults."""
        with self._lock:
            if announce is not None:
                self.announce = bool(announce)
            if announce_template is not None:
                self.announce_template = str(announce_template).strip() or DEFAULT_ANNOUNCE_TEMPLATE
            if speak_names is not None:
                mode = str(speak_names).strip().lower()
                self.speak_names = mode if mode in SPEAK_NAMES_MODES else "auto"
            if speak_names_template is not None:
                self.speak_names_template = (
                    str(speak_names_template).strip() or DEFAULT_SPEAK_NAMES_TEMPLATE
                )
            if multi_window is not None:
                try:
                    self.multi_window = max(1.0, float(multi_window))
                except (TypeError, ValueError):
                    self.multi_window = DEFAULT_MULTI_WINDOW

    def note_arrival(self, user: str) -> bool:
        """Record an accepted chat message; True if it is the user's first this session."""
        key = user.lower()
        with self._lock:
            now = self._clock()
            self._last_arrival[key] = now
            if len(self._last_arrival) > 2000:
                cutoff = now - max(self.multi_window, 600.0)
                for name, at in list(self._last_arrival.items()):
                    if at < cutoff:
                        del self._last_arrival[name]
            if key in self._seen:
                return False
            self._seen.add(key)
            return True

    def _multi_active(self, key: str, now: float) -> bool:
        cutoff = now - self.multi_window
        others = any(
            name != key and at >= cutoff for name, at in self._last_arrival.items()
        )
        return others

    def prefix(self, user: str, first: bool) -> str:
        """The words to say before this message ("" for none). No state change.

        Call at the moment the message is about to be spoken, then call
        ``mark_spoken`` once it actually was, so "speaker changed" follows
        what the audience hears, not arrival order.
        """
        key = user.lower()
        with self._lock:
            if first and self.announce:
                return fill_template(self.announce_template, user)
            if self.speak_names == "always":
                return fill_template(self.speak_names_template, user)
            if self.speak_names == "auto":
                if key != self._last_spoken and self._multi_active(key, self._clock()):
                    return fill_template(self.speak_names_template, user)
            return ""

    def compose(self, user: str, text: str, first: bool) -> str:
        """``text`` with its prefix, if any."""
        before = self.prefix(user, first)
        return f"{before} {text}" if before else text

    def mark_spoken(self, user: str) -> None:
        with self._lock:
            self._last_spoken = user.lower()

    def reset(self) -> int:
        """Forget the session (who has chatted, who spoke last). Returns how many were known."""
        with self._lock:
            count = len(self._seen)
            self._seen.clear()
            self._last_arrival.clear()
            self._last_spoken = None
            return count

    def chatters(self) -> int:
        with self._lock:
            return len(self._seen)
