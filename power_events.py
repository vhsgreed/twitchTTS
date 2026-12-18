"""Notice when the computer wakes up, so the engine can recover on its own.

After sleep, hibernate or Modern Standby the engine's Twitch socket is
usually dead without knowing it (no FIN ever arrives, and Windows keeps a
half-open TCP connection for hours), and the audio device under pygame can
be gone. :class:`ResumeWatcher` calls ``on_resume(reason)`` when either

* the wall clock jumps ahead of the watcher's own ticks (works on every OS,
  and also catches Modern Standby, where Windows freezes desktop apps
  instead of sending them a clean suspend), or
* Windows sends ``WM_POWERBROADCAST`` resume / ``WM_WTSSESSION_CHANGE``
  unlock to a hidden window (Windows only; best effort).

Several signals for one wake-up are merged into one call.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Callable

# The clock thread ticks this often; a wall-clock step larger than
# CLOCK_JUMP_SECONDS between two ticks means the process was not running.
TICK_SECONDS = 5.0
CLOCK_JUMP_SECONDS = 30.0
# Signals closer together than this are one wake-up (the clock jump and the
# Windows resume message arrive within seconds of each other).
DEBOUNCE_SECONDS = 20.0

RESUME = "resume"  # woke from sleep, hibernate or standby
UNLOCK = "unlock"  # session unlocked or reconnected; the machine kept running


class ResumeWatcher:
    """Call ``on_resume(kind, detail)`` after the computer wakes or unlocks.

    ``kind`` is :data:`RESUME` or :data:`UNLOCK`. Callbacks run on the
    watcher's own threads; keep them short and thread-safe.
    """

    def __init__(
        self,
        on_resume: Callable[[str, str], None],
        tick: float = TICK_SECONDS,
        jump: float = CLOCK_JUMP_SECONDS,
        debounce: float = DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._on_resume = on_resume
        self._tick = tick
        self._jump = jump
        self._debounce = debounce
        self._clock = clock
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_fired: dict[str, float] = {}
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        clock_thread = threading.Thread(target=self._watch_clock, name="resume-clock", daemon=True)
        clock_thread.start()
        self._threads.append(clock_thread)
        if os.name == "nt":
            win_thread = threading.Thread(target=self._watch_windows, name="resume-win32", daemon=True)
            win_thread.start()
            self._threads.append(win_thread)

    def stop(self) -> None:
        self._stop.set()

    def fire(self, kind: str, detail: str) -> bool:
        """Report a wake-up; returns False when it was merged into a recent one."""
        now = time.monotonic()
        with self._lock:
            # A resume also covers an unlock that follows it, not the reverse:
            # an unlock must not hide a real resume that arrives right after.
            recent = [self._last_fired.get(kind)]
            if kind == UNLOCK:
                recent.append(self._last_fired.get(RESUME))
            if any(t is not None and now - t < self._debounce for t in recent):
                return False
            self._last_fired[kind] = now
        try:
            self._on_resume(kind, detail)
        except Exception:  # noqa: BLE001 - a bad callback must not kill the watcher
            pass
        return True

    # ------------------------------------------------------------- portable
    def check_clock(self, last: float) -> float:
        """One tick of the clock watch: fire on a jump, return the new time."""
        now = self._clock()
        gap = now - last
        if gap > self._jump:
            self.fire(RESUME, f"computer was asleep for about {format_gap(gap)}")
        return now

    def _watch_clock(self) -> None:
        last = self._clock()
        while not self._stop.wait(self._tick):
            last = self.check_clock(last)

    # -------------------------------------------------------------- windows
    def _watch_windows(self) -> None:
        try:
            _win32_message_loop(self.fire, self._stop)
        except Exception:  # noqa: BLE001 - the clock watch still covers resume
            pass


def format_gap(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


# Win32 constants (winuser.h, wtsapi32.h).
WM_POWERBROADCAST = 0x0218
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
WM_WTSSESSION_CHANGE = 0x02B1
WTS_CONSOLE_CONNECT = 0x1
WTS_REMOTE_CONNECT = 0x3
WTS_SESSION_UNLOCK = 0x8
NOTIFY_FOR_THIS_SESSION = 0
WM_CLOSE = 0x0010


def classify_message(msg: int, wparam: int) -> tuple[str, str] | None:
    """Map a window message to (kind, detail), or None when it is not a wake-up."""
    if msg == WM_POWERBROADCAST and wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
        return RESUME, "Windows resumed from sleep"
    if msg == WM_WTSSESSION_CHANGE and wparam in (WTS_SESSION_UNLOCK, WTS_CONSOLE_CONNECT, WTS_REMOTE_CONNECT):
        return UNLOCK, "Windows session unlocked"
    return None


def _win32_message_loop(fire: Callable[[str, str], bool], stop: threading.Event) -> None:
    """Run a hidden top-level window that receives power and session messages.

    Message-only windows (HWND_MESSAGE) do not get WM_POWERBROADCAST, so this
    is an ordinary window that is never shown.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    def window_proc(hwnd, msg, wparam, lparam):
        try:
            hit = classify_message(msg, wparam)
            if hit is not None:
                fire(*hit)
        except Exception:  # noqa: BLE001 - never raise into Windows
            pass
        if msg == WM_POWERBROADCAST:
            return 1  # TRUE: allow the power change
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(window_proc)  # keep a reference for the window's lifetime
    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"TwitchTTSResumeWatcher{os.getpid()}"
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc
    wc.hInstance = hinstance
    wc.lpszClassName = class_name
    if not user32.RegisterClassW(ctypes.byref(wc)):
        raise ctypes.WinError(ctypes.get_last_error())
    hwnd = user32.CreateWindowExW(0, class_name, class_name, 0, 0, 0, 0, 0, None, None, hinstance, None)
    if not hwnd:
        raise ctypes.WinError(ctypes.get_last_error())

    registered = False
    try:
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
        wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
        wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
        registered = bool(wtsapi32.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION))
    except (OSError, AttributeError):
        wtsapi32 = None

    def close_on_stop() -> None:
        stop.wait()
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    threading.Thread(target=close_on_stop, name="resume-win32-stop", daemon=True).start()

    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_CLOSE and stop.is_set():
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        if registered and wtsapi32 is not None:
            wtsapi32.WTSUnRegisterSessionNotification(hwnd)
        user32.DestroyWindow(hwnd)
