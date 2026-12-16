"""Start a throwaway twitchTTS instance for local tests.

The instance gets its own config directory (``TWITCHTTS_CONFIG_DIR``), its own
HTTP/SSE ports, and a fake IRC server on loopback, so nothing touches the real
``config.json`` or Twitch. Used by tools/pentest_local.py and tools/leaktest.py.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class SSEReader(threading.Thread):
    """Collect Server-Sent Events from the stream port in a background thread."""

    def __init__(self, port: int, origin: str | None = None) -> None:
        super().__init__(daemon=True)
        self.port = port
        self.origin = origin
        self.events: list[dict] = []
        self.raw: list[str] = []
        self.status: int | None = None
        self._stop = threading.Event()

    def run(self) -> None:
        headers = {"Accept": "text/event-stream"}
        if self.origin:
            headers["Origin"] = self.origin
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                self.status = response.status
                for raw in response:
                    line = raw.decode("utf-8", errors="replace").rstrip("\n")
                    self.raw.append(line)
                    if line.startswith("data: "):
                        try:
                            self.events.append(json.loads(line[6:]))
                        except json.JSONDecodeError:
                            pass
                    if self._stop.is_set():
                        break
        except urllib.error.HTTPError as exc:
            self.status = exc.code
        except (urllib.error.URLError, OSError):
            self.status = None

    def stop(self) -> None:
        self._stop.set()

    def wait_for(self, predicate, timeout: float = 10.0) -> dict | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            for event in list(self.events):
                if predicate(event):
                    return event
            time.sleep(0.05)
        return None


class Instance:
    def __init__(self, tts_mode: str = "piper", log_path: Path | None = None) -> None:
        self.config_dir = Path(tempfile.mkdtemp(prefix="twitchtts-test-"))
        self.http_port = free_port()
        self.stream_port = free_port()
        self.irc_port = free_port()
        self.control_port = free_port()
        self.tts_mode = tts_mode
        self.process: subprocess.Popen | None = None
        self.fake_irc: subprocess.Popen | None = None
        self.log_path = log_path or (self.config_dir / "app.log")
        self._log = None

    # -- setup -----------------------------------------------------------
    def write_config(self, **overrides) -> None:
        example = json.loads((REPO / "config.example.json").read_text(encoding="utf-8"))
        example.update(
            {
                "twitch_channel": "testchannel",
                "http_port": self.http_port,
                "stream_port": self.stream_port,
                "tts_mode": self.tts_mode,
                "cooldown_seconds": 0,
                "max_chars": 200,
                "require_prefix": False,
                "audio": {"enabled": False, "volume": 0.8, "muted": False, "queue_size": 50},
            }
        )
        example.update(overrides)
        (self.config_dir / "config.json").write_text(
            json.dumps(example, indent=2), encoding="utf-8"
        )
        voices = REPO / "piper-voices"
        link = self.config_dir / "piper-voices"
        if voices.is_dir() and not link.exists():
            link.symlink_to(voices)

    def start(self, extra_args: list[str] | None = None, timeout: float = 30.0) -> "Instance":
        if not (self.config_dir / "config.json").exists():
            self.write_config()
        self._log = open(self.log_path, "wb")
        env = dict(os.environ)
        env.update(
            {
                "TWITCHTTS_CONFIG_DIR": str(self.config_dir),
                "TWITCHTTS_IRC_HOST": "127.0.0.1",
                "TWITCHTTS_IRC_PORT": str(self.irc_port),
                "PYTHONUNBUFFERED": "1",
            }
        )
        self.fake_irc = subprocess.Popen(
            [sys.executable, str(REPO / "tools" / "fake_irc.py"),
             "--port", str(self.irc_port), "--control-port", str(self.control_port)],
            cwd=REPO, stdout=self._log, stderr=subprocess.STDOUT, env=env,
        )
        self._wait_port(self.irc_port)
        self._wait_port(self.control_port)
        args = [sys.executable, str(REPO / "app.py"), "--no-audio"] + (extra_args or [])
        self.process = subprocess.Popen(
            args, cwd=REPO, stdout=self._log, stderr=subprocess.STDOUT, env=env
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"app exited early, see {self.log_path}")
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.http_port}/api/status", timeout=1
                ) as response:
                    if response.status == 200:
                        self._wait_join()
                        self._wait_port(self.stream_port)
                        return self
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        raise RuntimeError(f"app did not answer in time, see {self.log_path}")

    @staticmethod
    def _wait_port(port: int, timeout: float = 90.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"port {port} never opened")

    def _wait_join(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(line.startswith("JOIN ") for line in self.received_lines()):
                return
            time.sleep(0.1)

    # -- interaction -----------------------------------------------------
    def control(self, command: str) -> list[str]:
        with socket.create_connection(("127.0.0.1", self.control_port), timeout=5) as sock:
            sock.sendall((command + "\n").encode("utf-8"))
            stream = sock.makefile("rb")
            lines: list[str] = []
            while True:
                raw = stream.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip("\n")
                if text == "ok":
                    break
                lines.append(text)
        return lines

    def say(self, nick: str, text: str) -> None:
        self.control(f"say {nick} {text}")

    def raw_irc(self, line: str) -> None:
        self.control("raw " + line)

    def received_lines(self) -> list[str]:
        return self.control("lines")

    def sse(self, origin: str | None = None) -> SSEReader:
        reader = SSEReader(self.stream_port, origin=origin)
        reader.start()
        return reader

    def http(self, method: str, path: str, body: bytes | None = None,
             headers: dict | None = None, timeout: float = 15.0) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.http_port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def config(self) -> dict:
        status, _, body = self.http("GET", "/api/config")
        if status != 200:
            raise RuntimeError(f"/api/config returned {status}")
        return json.loads(body)

    def app_log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def stop(self) -> None:
        for proc in (self.process, self.fake_irc):
            if proc is None:
                continue
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if self._log:
            self._log.close()
