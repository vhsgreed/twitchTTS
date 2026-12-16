"""Child process for tools/leaktest.py: drive one engine (or the announce
tracker) N times and record RSS, threads, file descriptors and tracemalloc.

    python tools/leak_child.py <engine|announce> <count> <out.json> <repo>
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import tracemalloc

REPO = sys.argv[4] if len(sys.argv) > 4 else os.getcwd()
sys.path.insert(0, REPO)

import app  # noqa: E402
from announce import SpeakerTracker  # noqa: E402


def rss_bytes() -> int:
    with open("/proc/self/status", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    return 0


def fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


def temp_audio_files() -> int:
    patterns = (".mp3", ".wav", ".ogg")
    count = 0
    for name in os.listdir(tempfile.gettempdir()):
        lowered = name.lower()
        if lowered.endswith(patterns) and ("tts" in lowered or "edge" in lowered or "piper" in lowered):
            count += 1
    return count


def sample(messages: int, extra: dict | None = None) -> dict:
    row = {
        "messages": messages,
        "rss_mb": round(rss_bytes() / 1e6, 1),
        "threads": threading.active_count(),
        "fds": fd_count(),
        "temp_audio": temp_audio_files(),
    }
    if extra:
        row.update(extra)
    return row


def main() -> int:
    mode, count, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    every = max(1, count // 12)
    samples: list[dict] = []
    failures = 0
    error = None

    tracemalloc.start(20)
    started = time.time()
    blank = tracemalloc.take_snapshot()

    if mode == "announce":
        # Unique speakers every message: the worst case for the tracker.
        tracker = SpeakerTracker()
        tracker.configure(announce=True, speak_names="always")
        for i in range(count):
            user = f"chatter_{i}"
            first = tracker.note_arrival(user)
            tracker.compose(user, f"message {i}", first)
            tracker.mark_spoken(user)
            if i % every == 0:
                samples.append(sample(i, {"known": len(tracker._seen),
                                          "arrivals": len(tracker._last_arrival)}))
        snapshot_start = blank
        result_counts = {"known": len(tracker._seen), "arrivals": len(tracker._last_arrival)}
    else:
        app.TTS_MODE = mode
        app.TTS_FALLBACK = False
        app.edge_down_until = 0.0
        voice = app.voice_for(mode)
        for i in range(count):
            text = f"message {i} from chatter {i % 40} about the stream tonight"
            try:
                audio = app.generate_tts_audio_sync(text, voice)
                if not audio:
                    failures += 1
            except Exception as exc:  # noqa: BLE001 - report, do not hide
                failures += 1
                error = f"{type(exc).__name__}: {exc}"
                if failures > 3:
                    break
            if i % every == 0:
                samples.append(sample(i))
        snapshot_start = blank
        result_counts = {"failures": failures, "voice": voice}

    final = sample(count, result_counts)
    samples.append(final)
    snapshot_end = tracemalloc.take_snapshot()

    grown = []
    for stat in snapshot_end.compare_to(snapshot_start, "lineno")[:8]:
        if stat.size_diff > 0:
            grown.append({"where": f"{stat.traceback[0].filename.split('/')[-1]}:"
                                   f"{stat.traceback[0].lineno}",
                          "size_kb": round(stat.size_diff / 1024, 1),
                          "count": stat.count_diff})

    report = {
        "mode": mode,
        "count": count,
        "seconds": round(time.time() - started, 1),
        "samples": samples,
        "tracemalloc_top": grown,
        "tracemalloc_traced_mb": round(tracemalloc.get_traced_memory()[0] / 1e6, 1),
        "error": error,
    }
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
