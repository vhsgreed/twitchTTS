"""Hand freed heap memory back to the OS (Linux/glibc).

Each Piper message allocates and frees tens of MB of differently sized
tensors on onnxruntime's worker threads. glibc keeps those freed chunks in
per-thread arenas instead of returning them, so RSS climbed from ~150 MB to
~700 MB over 400 chat messages on a stock Ubuntu Python, and never came
down. ``malloc_trim(0)`` after each message keeps it near 155 MB and costs
well under a millisecond. On Windows, macOS and musl it does nothing.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import sys

_trim = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        _trim = _libc.malloc_trim  # glibc only; musl has no such symbol
        _trim.argtypes = [ctypes.c_size_t]
        _trim.restype = ctypes.c_int
    except (OSError, AttributeError):
        _trim = None


def trim_heap() -> None:
    """Return free heap pages to the OS where the C library supports it."""
    if _trim is not None:
        try:
            _trim(0)
        except Exception:
            pass


def set_process_name(name: str) -> None:
    """Linux: set the name shown by top, htop and System Monitor.

    Both processes of the app are otherwise listed as ``python3`` (or
    ``python``), next to any other Python program. Threads created after
    this call (onnxruntime's workers, for one) inherit the name. At most
    15 bytes are kept.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        PR_SET_NAME = 15
        libc.prctl(PR_SET_NAME, ctypes.c_char_p(name.encode()[:15]), 0, 0, 0)
    except (OSError, AttributeError):
        pass
