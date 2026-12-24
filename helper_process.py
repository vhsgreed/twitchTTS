"""Run a voice model in a helper process that can be ended.

onnxruntime and friends stay in memory once imported (45-70 MB even with no
model loaded), so the only way to give all of it back when another engine
takes over is to end the process. A crash or hang in the helper also cannot
take the engine down: the request fails, the fallback engine speaks, and the
next request starts a new helper.

``HelperProcess`` is the app's side, ``serve`` the helper's. They talk over
stdin/stdout: one JSON line per request, one JSON line plus the audio bytes
per reply.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from typing import Callable


def helper_command(flag: str, script: str) -> list[str]:
    """How to start a helper: the exe with ``flag``, or ``script`` from source."""
    if getattr(sys, "frozen", False):
        return [sys.executable, flag]
    return [sys.executable, os.path.abspath(script)]


class HelperProcess:
    """The helper process, one request at a time over stdin/stdout."""

    def __init__(self, name: str, command: Callable[[], list[str]]) -> None:
        self.name = name
        self.command = command
        self.proc: subprocess.Popen | None = None
        self.voice: str | None = None
        self.lock = threading.Lock()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _start(self) -> None:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            self.command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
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
                    raise RuntimeError(f"{self.name} helper stopped")
                reply = json.loads(header)
                size = int(reply.get("size", 0)) if reply.get("ok") else 0
                data = proc.stdout.read(size) if size else b""
                if len(data) != size:
                    raise RuntimeError(f"{self.name} helper stopped mid-reply")
            except (OSError, ValueError, RuntimeError) as exc:
                timed_out = not watchdog.is_alive()
                self._kill()
                if timed_out:
                    raise RuntimeError(
                        f"{self.name} helper did not answer within {int(timeout)} s"
                    ) from None
                raise RuntimeError(f"{self.name} helper failed: {exc}") from None
            finally:
                watchdog.cancel()
            if not reply.get("ok"):
                raise RuntimeError(str(reply.get("error") or f"{self.name} failed"))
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


def serve(
    process_name: str,
    load: Callable[[str], object],
    speak: Callable[[str, str], bytes],
) -> None:
    """Run as a helper: answer requests on stdin until it closes."""
    from memtrim import set_process_name

    set_process_name(process_name)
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
                load(str(request["voice"]))
            elif request.get("op") == "speak":
                data = speak(str(request["text"]), str(request["voice"]))
            else:
                raise ValueError(f"unknown request {request.get('op')!r}")
            header = {"ok": True, "size": len(data)}
        except Exception as exc:  # noqa: BLE001 - report it, keep serving
            header, data = {"ok": False, "error": str(exc) or type(exc).__name__}, b""
        out.write(json.dumps(header).encode("utf-8") + b"\n" + data)
        out.flush()
