"""Memory, thread and file-descriptor leak test for twitchTTS.

Drives N messages through each engine (Piper offline, edge-tts when the
network cooperates) and through the announce tracker, sampling RSS from
/proc, thread count, open file descriptors and temp audio files. A separate
pass runs the full app (fake IRC, HTTP, SSE) and samples the app process.

    python tools/leaktest.py --messages 200
    python tools/leaktest.py --messages 500 --engines piper edge --announce --http
    python tools/leaktest.py --messages 200 --json leak-results.json

Exit code 1 when a leak verdict fails (RSS slope above the threshold with no
plateau), 0 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from local_instance import REPO, Instance  # noqa: E402

RSS_SLOPE_LIMIT_MB_PER_100 = 3.0
PLATEAU_TOLERANCE = 0.05


def slope(samples: list[dict], key: str = "rss_mb") -> float:
    """Least-squares slope in units of ``key`` per 100 messages."""
    points = [(s["messages"], s[key]) for s in samples]
    if len(points) < 3:
        return 0.0
    n = len(points)
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    denominator = sum((x - mean_x) ** 2 for x, _ in points)
    if not denominator:
        return 0.0
    per_message = sum((x - mean_x) * (y - mean_y) for x, y in points) / denominator
    return per_message * 100


def plateau(samples: list[dict], key: str = "rss_mb") -> bool:
    """True when the second half of the run is essentially flat.

    Engines load their model and reach a working set in the first few hundred
    messages; a real leak keeps climbing after that. When the last quarter of
    samples sits within 5 percent of the previous quarter, RSS has levelled
    off (allocator arenas cause a few MB of jitter at that point).
    """
    values = [s[key] for s in samples]
    if len(values) < 8:
        return False
    quarter = len(values) // 4
    last = statistics.mean(values[-quarter:])
    previous = statistics.mean(values[-2 * quarter:-quarter])
    if previous <= 0:
        return False
    return abs(last - previous) / previous <= PLATEAU_TOLERANCE


def child_env() -> dict:
    env = dict(os.environ)
    test_dir = tempfile.mkdtemp(prefix="twitchtts-leak-")
    config = json.loads((REPO / "config.example.json").read_text(encoding="utf-8"))
    config.update({"tts_mode": "piper", "max_chars": 200, "twitch_channel": "testchannel"})
    (Path(test_dir) / "config.json").write_text(json.dumps(config), encoding="utf-8")
    voices = REPO / "piper-voices"
    if voices.is_dir():
        (Path(test_dir) / "piper-voices").symlink_to(voices)
    env["TWITCHTTS_CONFIG_DIR"] = test_dir
    env["PYTHONUNBUFFERED"] = "1"
    return env


def run_child(mode: str, count: int, python: str) -> dict:
    out = Path(tempfile.mkstemp(prefix=f"leak-{mode}-", suffix=".json")[1])
    print(f"\n== {mode}: {count} messages ==")
    started = time.time()
    proc = subprocess.run(
        [python, str(REPO / "tools" / "leak_child.py"), mode, str(count), str(out), str(REPO)],
        env=child_env(), capture_output=True, text=True, timeout=1800,
    )
    if proc.returncode != 0:
        print(proc.stdout[-2000:])
        print(proc.stderr[-3000:])
        raise SystemExit(f"leak child for {mode} failed")
    report = json.loads(out.read_text(encoding="utf-8"))
    out.unlink(missing_ok=True)
    report["wall_seconds"] = round(time.time() - started, 1)
    return report


def run_full_app(count: int, python: str) -> dict:
    print(f"\n== full app (fake IRC + HTTP + SSE): {count} messages ==")
    inst = Instance()
    samples = []
    try:
        inst.start()
        sse = inst.sse()
        sse.wait_for(lambda e: False, timeout=0.5)
        pid = inst.process.pid
        started = time.time()
        every = max(1, count // 12)
        chats = 0
        for i in range(count):
            inst.say(f"user{i % 200}", f"message {i} testing the announce path and stream")
            if i % every == 0:
                samples.append(_proc_sample(pid, i))
            if i % 25 == 0:
                time.sleep(0.05)  # stay under the per-user cooldown of 0 anyway
        time.sleep(2)
        chats = sum(1 for event in sse.events if event.get("type") == "chat")
        samples.append(_proc_sample(pid, count))
        sse.stop()
        report = {
            "mode": "full-app",
            "count": count,
            "seconds": round(time.time() - started, 1),
            "samples": samples,
            "chat_events_seen": chats,
            "tracemalloc_top": [],
            "error": None,
        }
    finally:
        inst.stop()
    return report


def _proc_sample(pid: int, messages: int) -> dict:
    rss = 0
    threads = 0
    with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1]) * 1024
            elif line.startswith("Threads:"):
                threads = int(line.split()[1])
    try:
        fds = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        fds = -1
    return {
        "messages": messages,
        "rss_mb": round(rss / 1e6, 1),
        "threads": threads,
        "fds": fds,
        "temp_audio": 0,
    }


def summarise(report: dict) -> dict:
    samples = report["samples"]
    warm = samples[2:] if len(samples) > 3 else samples
    rss_slope = slope(warm)
    tail_slope = slope(samples[len(samples) // 2:]) if len(samples) > 4 else 0.0
    fd_slope = slope(warm, "fds")
    thread_delta = (warm[-1]["threads"] - warm[0]["threads"]) if warm else 0
    errors = report.get("error")
    failures = report.get("failures", 0)
    verdict = "ok"
    if errors and failures >= report.get("count", 1):
        verdict = "skipped (engine unavailable)"
    elif rss_slope > RSS_SLOPE_LIMIT_MB_PER_100 and not plateau(warm):
        verdict = "LEAK: rising without plateau"
    return {
        "mode": report["mode"],
        "messages": report["count"],
        "samples": [[s["messages"], s["rss_mb"]] for s in samples],
        "wall_seconds": report.get("wall_seconds"),
        "rss_start_mb": samples[0]["rss_mb"] if samples else None,
        "rss_end_mb": samples[-1]["rss_mb"] if samples else None,
        "rss_peak_mb": max((s["rss_mb"] for s in samples), default=None),
        "rss_slope_mb_per_100": round(rss_slope, 2),
        "rss_tail_slope_mb_per_100": round(tail_slope, 2),
        "plateau": plateau(warm),
        "fd_slope_per_100": round(fd_slope, 3),
        "fds_end": samples[-1]["fds"] if samples else None,
        "threads_start": samples[0]["threads"] if samples else None,
        "threads_end": samples[-1]["threads"] if samples else None,
        "thread_delta": thread_delta,
        "temp_audio_files": samples[-1]["temp_audio"] if samples else None,
        "tracemalloc_top": report.get("tracemalloc_top", [])[:5],
        "traced_mb": report.get("tracemalloc_traced_mb"),
        "extra": {k: v for k, v in report.items() if k in ("known", "arrivals", "failures")},
        "failures": failures,
        "verdict": verdict,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="twitchTTS leak test")
    parser.add_argument("--messages", type=int, default=200)
    parser.add_argument("--engines", nargs="*", default=["piper"])
    parser.add_argument("--announce", action="store_true")
    parser.add_argument("--http", action="store_true")
    parser.add_argument("--python", default=sys.executable,
                        help="interpreter with piper-tts/edge-tts installed")
    parser.add_argument("--json", help="write the summary as JSON")
    args = parser.parse_args()

    results = []
    for engine in args.engines:
        results.append(summarise(run_child(engine, args.messages, args.python)))
    if args.announce:
        results.append(summarise(run_child("announce", args.messages, args.python)))
    if args.http:
        results.append(summarise(run_full_app(args.messages, args.python)))

    print("\n=== summary ===")
    header = (f"{'mode':10} {'msgs':>5} {'rss start':>9} {'rss end':>8} {'peak':>7} "
              f"{'MB/100':>7} {'plateau':>7} {'threads':>8} {'fds':>6} verdict")
    print(header)
    print("-" * len(header))
    for row in results:
        print(f"{row['mode']:10} {row['messages']:>5} {row['rss_start_mb']:>9} "
              f"{row['rss_end_mb']:>8} {row['rss_peak_mb']:>7} {row['rss_slope_mb_per_100']:>7} "
              f"{str(row['plateau']):>7} {row['threads_start']}->{row['threads_end']:<5} "
              f"{row['fds_end']:>6} {row['verdict']}")
        if row["tracemalloc_top"]:
            top = row["tracemalloc_top"][0]
            print(f"{'':10} top growth: {top['where']} +{top['size_kb']} KB ({top['count']} objects)")
        if row.get("failures"):
            print(f"{'':10} engine failures: {row['failures']}")

    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"\nwrote {args.json}")
    return 1 if any(r["verdict"].startswith("LEAK") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
