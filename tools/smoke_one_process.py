"""Smoke test: the desktop app runs the window and the engine in one process.

Starts the app (or a built exe) with a throwaway config and a closed IRC
port, waits for the engine's API, checks that no child process was started,
prints the memory used, and quits the app.

    python tools/smoke_one_process.py                  # from source
    python tools/smoke_one_process.py dist/twitchTTS.exe

A PyInstaller one-file exe runs as a small bootloader plus one child; with
an exe the check is "at most one child". Needs psutil (CI installs it).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import psutil

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> int:
    exe = sys.argv[1] if len(sys.argv) > 1 else None
    tmp = tempfile.mkdtemp(prefix="twitchtts-smoke-")
    http_port, stream_port = free_port(), free_port()
    with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "twitch_channel": "",
            "http_port": http_port,
            "stream_port": stream_port,
            "tts_mode": "espeak" if sys.platform.startswith("linux") else "system",
            "tts_fallback": False,
            "piper_auto_download": False,
            "audio": {"enabled": False},
        }, fh)
    env = dict(
        os.environ,
        TWITCHTTS_CONFIG_DIR=tmp,
        TWITCHTTS_IRC_HOST="127.0.0.1",
        TWITCHTTS_IRC_PORT=str(free_port()),
        XDG_RUNTIME_DIR=tmp,  # own single-instance lock
    )
    cmd = [exe] if exe else [sys.executable, str(REPO / "twitchtts_app.py")]
    proc = subprocess.Popen(cmd, env=env, cwd=str(REPO))
    max_children = 1 if exe else 0
    try:
        cfg = None
        for _ in range(120):
            if proc.poll() is not None:
                print(f"FAIL: app exited early with code {proc.returncode}")
                return 1
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/config", timeout=3) as resp:
                    cfg = json.loads(resp.read().decode("utf-8"))
                break
            except OSError:
                time.sleep(1)
        if cfg is None:
            print("FAIL: engine API never answered")
            return 1
        time.sleep(5)  # let the engine finish starting its threads
        root = psutil.Process(proc.pid)
        children = root.children(recursive=True)
        tree = [root, *children]
        for p in tree:
            try:
                mem = p.memory_full_info()
                extra = f" uss={getattr(mem, 'uss', 0) / 2**20:.1f} MB"
            except (psutil.AccessDenied, AttributeError):
                mem, extra = p.memory_info(), ""
            print(f"pid {p.pid} {p.name()}: rss={mem.rss / 2**20:.1f} MB{extra} threads={p.num_threads()}")
        if len(children) > max_children:
            print(f"FAIL: expected at most {max_children} child process(es), found {len(children)}")
            return 1
        print(f"OK: window and engine share one process (engine mode {cfg.get('tts_mode')})")
        return 0
    finally:
        try:
            leftovers = psutil.Process(proc.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            leftovers = []
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        for child in leftovers:  # a one-file exe's real app process
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass


if __name__ == "__main__":
    sys.exit(main())
