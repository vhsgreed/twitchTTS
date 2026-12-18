"""The engine runs in the desktop app's process: start, stop, restart.

These start the real engine (``app.main``) on a thread, as the desktop app
does, against a throwaway config with free ports and no Twitch connection.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from engine_host import EngineHost


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_free(port: int) -> bool:
    with socket.socket() as sock:
        if os.name != "nt":
            # As the engine binds: closed connections in TIME_WAIT do not
            # block it. (On Windows this option would allow binding over a
            # live socket, and TIME_WAIT never blocks a bind there.)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class EngineHostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.http_port = _free_port()
        self.stream_port = _free_port()
        self.write_config(channel="")
        env = {
            "TWITCHTTS_CONFIG_DIR": self.tmp.name,
            # A closed local port: the IRC listener retries, never reaches Twitch.
            "TWITCHTTS_IRC_HOST": "127.0.0.1",
            "TWITCHTTS_IRC_PORT": str(_free_port()),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The host re-imports app; give the other test modules theirs back.
        saved = sys.modules.get("app")
        self.addCleanup(lambda: sys.modules.__setitem__("app", saved) if saved else sys.modules.pop("app", None))
        self.log: list[str] = []
        self.host = EngineHost(log=self.log.append)
        self.addCleanup(self.host.stop)

    def write_config(self, channel: str) -> None:
        cfg = {
            "twitch_channel": channel,
            "http_port": self.http_port,
            "stream_port": self.stream_port,
            "tts_mode": "piper",
            "tts_fallback": False,
            "piper_auto_download": False,
            "audio": {"enabled": False},
        }
        with open(os.path.join(self.tmp.name, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)

    def api(self, path: str):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.http_port}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def wait_for_api(self, path: str = "/api/config", timeout: float = 30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return self.api(path)
            except OSError:
                time.sleep(0.2)
        self.fail(f"engine API never answered; log: {self.log[-20:]}")

    def open_stream(self) -> socket.socket:
        deadline = time.monotonic() + 30
        while True:
            try:
                sock = socket.create_connection(("127.0.0.1", self.stream_port), timeout=5)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        sock.recv(1024)  # headers: the client is registered
        return sock

    def test_runs_on_a_thread_of_this_process(self):
        before = threading.active_count()
        self.host.start()
        self.wait_for_api()
        self.assertTrue(self.host.running)
        self.assertGreater(threading.active_count(), before)
        self.assertIs(self.host.module, sys.modules["app"])

    def test_stop_releases_ports_with_a_stream_client_connected(self):
        self.host.start()
        self.wait_for_api()
        stream = self.open_stream()
        self.addCleanup(stream.close)
        started = time.monotonic()
        self.assertTrue(self.host.stop(timeout=10))
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(self.host.running)
        self.assertTrue(_port_free(self.http_port), "HTTP port still bound")
        self.assertTrue(_port_free(self.stream_port), "SSE port still bound")
        self.assertIn("[engine exited]", self.log)

    def test_restart_picks_up_the_saved_config(self):
        self.host.start()
        self.assertEqual(self.wait_for_api()["twitch_channel"], "")
        first = self.host.module
        self.write_config(channel="newchannel")
        self.assertTrue(self.host.restart())
        cfg = self.wait_for_api()
        self.assertEqual(cfg["twitch_channel"], "newchannel")
        self.assertIsNot(self.host.module, first)

    def test_crash_is_logged_not_raised(self):
        with mock.patch.object(EngineHost, "_import_app", side_effect=RuntimeError("boom")):
            self.host.start()
            self.host._thread.join(5)
        self.assertFalse(self.host.running)
        self.assertTrue(any("boom" in line for line in self.log))
        self.assertEqual(self.log[-1], "[engine exited]")


if __name__ == "__main__":
    unittest.main()
