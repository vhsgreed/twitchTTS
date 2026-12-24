"""Measure the engine's memory on each TTS engine, and across switches.

Imports the engine with a throwaway config, then for every engine that can
run here: switch to it, speak a few chat lines, and print the process RSS.
Ends by switching back to the first engine to show the others were let go.

    python tools/engine_memory.py            # needs psutil

Used by the CI workflow on Windows and Linux; numbers vary by machine.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TWITCHTTS_CONFIG_DIR", tempfile.mkdtemp(prefix="ttsmem-"))

import psutil  # noqa: E402

import app  # noqa: E402

LINES = ["hello chat", "thanks for the follow", "that was a great play, well done everyone"]


def rss_mb() -> float:
    return psutil.Process().memory_info().rss / 1024 / 1024


def wait_ready() -> None:
    if not app.engine_ready.wait(600):
        raise SystemExit("engine switch did not finish")


def speak(mode: str) -> str:
    try:
        for line in LINES:
            app.TTS_ENGINES[mode](line, app.voice_for(mode))
        return "spoke"
    except Exception as exc:  # noqa: BLE001 - report and carry on
        return f"failed: {app._short_error(exc)[:40]}"


def main() -> None:
    app.TTS_FALLBACK = False
    modes = [m for m in app.TTS_MODES if app.mode_unsupported(m) is None]
    print(f"engines here: {', '.join(modes)}")
    print(f"{'step':34s} {'RSS MB':>8s}  modules")
    print(f"{'after import (' + app.TTS_MODE + ')':34s} {rss_mb():8.1f}")
    order = modes + modes[:1]
    for i, mode in enumerate(order):
        if not app.switch_engine(mode):
            app._load_engine(mode)
        wait_ready()
        result = speak(mode)
        time.sleep(0.5)
        loaded = []
        if "edge_tts" in sys.modules:
            loaded.append("edge-tts imported")
        if app.piper_engine.loaded_voices():
            loaded.append(f"piper: {', '.join(app.piper_engine.loaded_voices())}")
        for engine in (app.piper_engine, *app.MODEL_ENGINES.values()):
            helper = engine._worker.proc
            if helper is not None and helper.poll() is None:
                mb = psutil.Process(helper.pid).memory_info().rss / 1024 / 1024
                loaded.append(f"{engine._worker.name} helper process {mb:.1f} MB")
        label = f"{'back on' if i == len(order) - 1 else 'on'} {mode} ({result})"
        print(f"{label:34s} {rss_mb():8.1f}  {'; '.join(loaded) or '-'}")


if __name__ == "__main__":
    main()
