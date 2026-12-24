"""Smoke test: the app downloads Kitten and Pocket and speaks with both.

    python tools/smoke_model_engines.py [path/to/twitchTTS.exe]

Runs the engine alone (``--engine``) with a config folder whose name is not
plain ASCII, as many Windows user names are. Needs internet: the models
come from Hugging Face (about 160 MB).
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
from smoke_one_process import free_port  # noqa: E402

START_SECONDS = 120
SPEAK_SECONDS = 300


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="twitchtts-sm\u00f6ke-"))
    port = free_port()
    (tmp / "config.json").write_text(json.dumps({
        "twitch_channel": "", "http_port": port, "stream_port": free_port(),
        "tts_mode": "system" if os.name == "nt" else "espeak",
        "tts_fallback": False, "piper_auto_download": False, "web_ui": True,
        "audio": {"enabled": False},
    }), encoding="utf-8")
    env = dict(os.environ, TWITCHTTS_CONFIG_DIR=str(tmp), TWITCHTTS_IRC_HOST="127.0.0.1",
               TWITCHTTS_IRC_PORT=str(free_port()))
    app = [sys.argv[1]] if len(sys.argv) > 1 else [sys.executable, str(REPO / "twitchtts_app.py")]
    proc = subprocess.Popen([*app, "--engine"], env=env, cwd=str(REPO))

    def call(path: str, body: dict | None = None) -> bytes:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(body).encode() if body else None,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()

    def wait_for(what: str, seconds: float, attempt) -> bytes:
        deadline = time.monotonic() + seconds
        while True:
            if proc.poll() is not None:
                raise SystemExit(f"FAIL: the engine exited with code {proc.returncode}")
            try:
                return attempt()
            except OSError as exc:  # not up yet, or the voice is still downloading
                if time.monotonic() > deadline:
                    raise SystemExit(f"FAIL: {what}: {exc}") from None
                time.sleep(2)

    try:
        wait_for("the engine never answered", START_SECONDS, lambda: call("/api/config"))
        for mode in ("kitten", "pocket"):
            call("/api/voice", {"mode": mode})
            wait_for(f"{mode} never spoke", SPEAK_SECONDS, lambda: call("/api/tts?text=hello%20stream"))
            started = time.monotonic()
            audio = call("/api/tts?text=this%20is%20a%20smoke%20test")
            took = time.monotonic() - started
            if audio[:4] != b"RIFF" or len(audio) < 20000:
                print(f"FAIL: {mode} returned {len(audio)} bytes")
                return 1
            print(f"{mode} OK: {len(audio)} bytes in {took:.2f} s")
        return 0
    finally:
        proc.kill()


if __name__ == "__main__":
    sys.exit(main())
