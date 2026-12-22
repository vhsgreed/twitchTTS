"""Tests for the local HTTP surface: routing, origin policy, input limits.

These drive the real handler through make_http_server() on port 0, so the
request parsing, headers, and JSON handling are exercised end to end.
"""

import http.client
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import app
import config

LOOPBACK = "http://localhost:8080"
EVIL = "https://evil.example"


class HTTPTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        (cls.root / "index.html").write_text("<html><body>ui</body></html>", encoding="utf-8")
        (cls.root / "styles.css").write_text("body{}", encoding="utf-8")
        cls.server = app.make_http_server(port=0, web_root=cls.root)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def raw(self, payload: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(payload)
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        return b"".join(chunks)


class StaticFileTests(HTTPTestBase):
    def test_index_is_served(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"ui", body)
        self.assertEqual(headers.get("Cache-Control"), "no-store, no-cache, must-revalidate")

    def test_missing_file_is_404(self):
        self.assertEqual(self.request("GET", "/nope.html")[0], 404)

    def test_path_traversal_cannot_escape_the_web_root(self):
        secret = self.root.parent / "secret-outside-root.txt"
        secret.write_text("TOP SECRET", encoding="utf-8")
        self.addCleanup(secret.unlink)
        for path in ("/../secret-outside-root.txt", "/%2e%2e/secret-outside-root.txt",
                     "/..%2fsecret-outside-root.txt", "/%2e%2e%2fsecret-outside-root.txt"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertNotEqual(status, 200, f"{path} served a file outside the root")
                self.assertNotIn(b"TOP SECRET", body)


class ApiRoutingTests(HTTPTestBase):
    def test_config_reports_runtime_settings(self):
        status, headers, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        data = json.loads(body)
        self.assertIn("speak_names", data)
        self.assertIn("audio", data)
        self.assertEqual(data["stream_port"], app.STREAM_PORT)

    def test_status_endpoint(self):
        status, headers, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn(data["status"], ("ok", "starting", "error"))
        self.assertIn("uptime", data)

    def test_piper_catalog(self):
        voices = [{"name": "en_US-amy-low", "quality": "low"}]
        with mock.patch.object(app.piper_engine, "catalog", return_value=voices):
            status, headers, body = self.request("GET", "/api/piper/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), voices)

    def test_unknown_api_path_is_404(self):
        self.assertEqual(self.request("GET", "/api/nope")[0], 404)
        self.assertEqual(self.request("POST", "/api/nope", body=b"{}")[0], 404)

    def test_unsupported_method_is_rejected(self):
        self.assertEqual(self.request("DELETE", "/api/config")[0], 501)

    def test_malformed_request_line_gets_400(self):
        response = self.raw(b"GARBAGE\r\n\r\n")
        # http.server answers an unparsable request line as HTTP/0.9: the 400
        # error page is sent without a status line.
        self.assertIn(b"Error code: 400", response)

    def test_oversized_header_does_not_crash_the_server(self):
        payload = b"GET / HTTP/1.1\r\nHost: localhost\r\nX-Big: " + b"a" * 70000 + b"\r\n\r\n"
        response = self.raw(payload)
        self.assertNotIn(b" 200 ", response.split(b"\r\n")[0])
        # The server keeps serving afterwards.
        self.assertEqual(self.request("GET", "/api/status")[0], 200)


class OriginPolicyTests(HTTPTestBase):
    def test_cross_origin_get_is_rejected(self):
        for path in ("/api/config", "/api/status", "/api/voices?mode=piper", "/api/piper/catalog"):
            with self.subTest(path=path):
                status, _, _ = self.request("GET", path, headers={"Origin": EVIL})
                self.assertEqual(status, 403)

    def test_cross_origin_post_is_rejected(self):
        for path in ("/api/config", "/api/voice", "/api/control"):
            with self.subTest(path=path):
                status, _, _ = self.request(
                    "POST", path, body=b"{}", headers={"Origin": EVIL}
                )
                self.assertEqual(status, 403)

    def test_referer_only_requests_from_elsewhere_are_rejected(self):
        status, _, _ = self.request(
            "GET", "/api/config", headers={"Referer": "https://evil.example/page"}
        )
        self.assertEqual(status, 403)

    def test_loopback_origin_is_accepted(self):
        status, _, _ = self.request("GET", "/api/config", headers={"Origin": LOOPBACK})
        self.assertEqual(status, 200)

    def test_null_origin_is_rejected_for_writes(self):
        status, _, _ = self.request(
            "POST", "/api/control", body=b'{"action":"mute"}', headers={"Origin": "null"}
        )
        self.assertEqual(status, 403)


class ConfigWriteTests(HTTPTestBase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(config, "get_config_dir", return_value=self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.saved = {k: getattr(app, k) for k in (
            "CONFIG", "TWITCH_CHANNEL", "COMMAND_PREFIX", "REQUIRE_PREFIX",
            "SPECIAL_USERS", "COOLDOWN_SECONDS", "MAX_CHARS", "QUEUE_SIZE",
            "AUDIO_ENABLED_BY_DEFAULT", "server_voice", "TTS_MODE", "TTS_FALLBACK",
            "PIPER_VOICE", "SYSTEM_VOICE")}
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self.saved.items():
            setattr(app, key, value)

    def _post_config(self, payload, origin=LOOPBACK):
        return self.request(
            "POST",
            "/api/config",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Origin": origin, "Content-Type": "application/json"},
        )

    def test_valid_save_is_persisted_and_applied(self):
        status, _, body = self._post_config({"twitch_channel": "newchan", "max_chars": 120})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["twitch_channel"], "newchan")
        saved = json.loads((Path(self.tmp.name) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["twitch_channel"], "newchan")
        self.assertEqual(app.TWITCH_CHANNEL, "newchan")
        self.assertEqual(app.MAX_CHARS, 120)

    def test_channel_with_crlf_is_normalised_before_saving(self):
        status, _, body = self._post_config({"twitch_channel": "Foo\r\nQUIT :pwned"})
        self.assertEqual(status, 200)
        saved = json.loads((Path(self.tmp.name) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["twitch_channel"], "foo")
        self.assertEqual(app.TWITCH_CHANNEL, "foo")

    def test_empty_channel_is_rejected(self):
        status, _, _ = self._post_config({"twitch_channel": "\r\n"})
        self.assertEqual(status, 400)

    def test_numeric_fields_are_coerced(self):
        status, _, _ = self._post_config({"cooldown_seconds": "7", "max_chars": "99"})
        self.assertEqual(status, 200)
        self.assertEqual(app.COOLDOWN_SECONDS, 7.0)

    def test_bad_numeric_field_is_rejected_without_writing(self):
        status, _, _ = self._post_config({"http_port": "not-a-port"})
        self.assertEqual(status, 400)
        self.assertFalse((Path(self.tmp.name) / "config.json").exists())

    def test_bad_audio_value_is_rejected(self):
        status, _, _ = self._post_config({"audio": {"volume": "loud"}})
        self.assertEqual(status, 400)

    def test_invalid_json_body_is_rejected(self):
        status, _, _ = self.request(
            "POST", "/api/config", body=b"{nope", headers={"Origin": LOOPBACK}
        )
        self.assertEqual(status, 400)

    def test_oversized_body_is_rejected(self):
        body = json.dumps({"twitch_channel": "x" * 5000}).encode("utf-8")
        status, _, _ = self.request(
            "POST", "/api/config", body=body,
            headers={"Origin": LOOPBACK, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)

    def test_negative_content_length_is_rejected(self):
        # http.client refuses to build this; send it raw instead.
        payload = (
            b"POST /api/config HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\n"
            b"Content-Length: -1\r\n\r\n"
        )
        response = self.raw(payload)
        self.assertNotIn(b" 200 ", response.split(b"\r\n")[0])


class ControlTests(HTTPTestBase):
    def setUp(self):
        saved = (dict(app.audio_state), app.audio_player, app.speakers)
        self.addCleanup(self._restore, *saved)
        app.audio_player = None

    @staticmethod
    def _restore(state, player, speakers):
        app.audio_state.clear()
        app.audio_state.update(state)
        app.audio_player = player
        app.speakers = speakers

    def _control(self, payload):
        return self.request(
            "POST", "/api/control", body=json.dumps(payload).encode("utf-8"),
            headers={"Origin": LOOPBACK, "Content-Type": "application/json"},
        )

    def test_mute_and_unmute(self):
        self.assertEqual(self._control({"action": "mute"})[0], 200)
        self.assertTrue(app.audio_state["muted"])
        self.assertEqual(self._control({"action": "unmute"})[0], 200)
        self.assertFalse(app.audio_state["muted"])

    def test_volume_is_clamped(self):
        self._control({"action": "volume", "value": 7})
        self.assertEqual(app.audio_state["volume"], 1.0)
        self._control({"action": "volume", "value": -3})
        self.assertEqual(app.audio_state["volume"], 0.0)
        self.assertEqual(self._control({"action": "volume", "value": "x"})[0], 400)

    def test_unknown_action_is_400(self):
        self.assertEqual(self._control({"action": "explode"})[0], 400)
        self.assertEqual(self._control({})[0], 400)
        self.assertEqual(self._control({"action": 3})[0], 400)

    def test_reset_session_forgets_chatters(self):
        app.speakers.note_arrival("someone")
        status, _, _ = self._control({"action": "reset_session"})
        self.assertEqual(status, 200)
        self.assertEqual(app.speakers.chatters(), 0)


class TtsEndpointTests(HTTPTestBase):
    def setUp(self):
        saved = (app.TTS_MODE, app.TTS_FALLBACK, app.edge_down_until)
        self.addCleanup(self._restore, *saved)
        app.TTS_MODE, app.TTS_FALLBACK = "edge", True

    @staticmethod
    def _restore(mode, fallback, down_until):
        app.TTS_MODE, app.TTS_FALLBACK, app.edge_down_until = mode, fallback, down_until

    def test_missing_text_is_400(self):
        self.assertEqual(self.request("GET", "/api/tts")[0], 400)
        self.assertEqual(self.request("GET", "/api/tts?text=%20%20")[0], 400)

    def test_text_over_max_chars_is_400(self):
        text = "a" * (app.MAX_CHARS + 1)
        self.assertEqual(self.request("GET", f"/api/tts?text={text}")[0], 400)

    def test_audio_is_returned_with_the_right_content_type(self):
        with mock.patch.object(app, "generate_tts_audio_sync", return_value=b"RIFF1234") as gen:
            status, headers, body = self.request("GET", "/api/tts?text=hello")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "audio/wav")
        self.assertEqual(body, b"RIFF1234")
        self.assertEqual(gen.call_args[0][0], "hello")

    def test_engine_error_is_500_and_does_not_crash(self):
        with mock.patch.object(app, "generate_tts_audio_sync", side_effect=RuntimeError("no engine")), \
                mock.patch.object(app, "app_log"):
            self.assertEqual(self.request("GET", "/api/tts?text=hello")[0], 500)
        self.assertEqual(self.request("GET", "/api/status")[0], 200)

    def test_timeout_is_504(self):
        import concurrent.futures
        with mock.patch.object(app.tts_executor, "submit",
                               side_effect=concurrent.futures.TimeoutError()), \
                mock.patch.object(app, "app_log"):
            self.assertEqual(self.request("GET", "/api/tts?text=hello")[0], 504)

    def test_urls_and_emotes_are_stripped_before_synthesis(self):
        with mock.patch.object(app, "generate_tts_audio_sync", return_value=b"ID3") as gen:
            self.request("GET", "/api/tts?text=hi%20https%3A%2F%2Fevil.example")
        self.assertEqual(gen.call_args[0][0], "hi")


class VoiceEndpointTests(HTTPTestBase):
    def test_unknown_mode_is_400(self):
        status, _, _ = self.request(
            "POST", "/api/voice", body=b'{"mode":"magic"}', headers={"Origin": LOOPBACK}
        )
        self.assertEqual(status, 400)

    def test_empty_voice_is_400(self):
        status, _, _ = self.request(
            "POST", "/api/voice", body=b'{"voice":"  "}', headers={"Origin": LOOPBACK}
        )
        self.assertEqual(status, 400)

    def test_unknown_voice_mode_list_is_400(self):
        self.assertEqual(self.request("GET", "/api/voices?mode=magic")[0], 400)


class HostHeaderTests(HTTPTestBase):
    """A browser page on evil.example rebinding DNS to 127.0.0.1 sends
    Host: evil.example; the app must refuse it."""

    def test_foreign_host_is_rejected(self):
        for path in ("/api/config", "/api/tts?text=hi", "/", "/index.html"):
            with self.subTest(path=path):
                status, _, _ = self.request(
                    "GET", path, headers={"Host": "evil.example:8080"}
                )
                self.assertEqual(status, 403)

    def test_loopback_hosts_are_accepted(self):
        for host in (f"localhost:{self.port}", f"127.0.0.1:{self.port}",
                     f"[::1]:{self.port}", "localhost", "127.0.0.1"):
            with self.subTest(host=host):
                status, _, _ = self.request("GET", "/api/status", headers={"Host": host})
                self.assertEqual(status, 200)

    def test_host_with_trailing_dot_and_case(self):
        for host in (f"LOCALHOST:{self.port}", f"localhost.:{self.port}"):
            with self.subTest(host=host):
                status, _, _ = self.request("GET", "/api/status", headers={"Host": host})
                self.assertEqual(status, 200)

    def test_empty_host_is_rejected(self):
        payload = b"GET /api/config HTTP/1.1\r\nHost: \r\n\r\n"
        response = self.raw(payload)
        self.assertIn(b" 403 ", response.split(b"\r\n")[0])

    def test_http10_request_without_host_is_still_served(self):
        response = self.raw(b"GET /api/status HTTP/1.0\r\n\r\n")
        self.assertIn(b" 200 ", response.split(b"\r\n")[0])


class FetchMetadataTests(HTTPTestBase):
    """Sec-Fetch-Site tells us where a request really came from, even when
    the page suppresses Origin and Referer."""

    def test_cross_site_fetch_is_rejected_even_without_origin(self):
        status, _, _ = self.request("GET", "/api/tts?text=hi",
                                    headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_same_site_without_a_loopback_origin_is_rejected(self):
        status, _, _ = self.request("POST", "/api/control", body=b'{"action":"mute"}',
                                    headers={"Sec-Fetch-Site": "same-site"})
        self.assertEqual(status, 403)

    def test_same_site_from_the_local_ui_is_allowed(self):
        # The page on port 8080 loads /api and the SSE port 8081: same-site,
        # different origin. This is how the real UI talks to the engine.
        status, _, _ = self.request("GET", "/api/status",
                                    headers={"Sec-Fetch-Site": "same-site", "Origin": LOOPBACK})
        self.assertEqual(status, 200)
        status, _, _ = self.request("POST", "/api/control", body=b'{"action":"unmute"}',
                                    headers={"Sec-Fetch-Site": "same-site", "Origin": LOOPBACK})
        self.assertEqual(status, 200)

    def test_same_site_from_a_foreign_origin_is_rejected(self):
        status, _, _ = self.request("GET", "/api/config",
                                    headers={"Sec-Fetch-Site": "same-site", "Origin": EVIL})
        self.assertEqual(status, 403)

    def test_same_origin_and_user_initiated_are_allowed(self):
        for value in ("same-origin", "none"):
            with self.subTest(value=value):
                status, _, _ = self.request("GET", "/api/status",
                                            headers={"Sec-Fetch-Site": value})
                self.assertEqual(status, 200)

    def test_cross_site_static_file_is_allowed(self):
        status, _, _ = self.request("GET", "/index.html",
                                    headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 200)


class WebUIToggleTests(HTTPTestBase):
    """The browser page is off by default while host audio works."""

    def setUp(self):
        patches = [
            mock.patch.object(app, "WEB_UI_ENABLED", False),
            mock.patch.object(app, "audio_enabled", True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_page_is_not_served_when_off(self):
        for path in ("/", "/index.html", "/styles.css"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 404)
                self.assertEqual(self.request("HEAD", path)[0], 404)

    def test_browser_tts_endpoint_is_off_too(self):
        with mock.patch.object(app, "generate_tts_audio_sync") as synth:
            status, _, _ = self.request("GET", "/api/tts?text=hello")
        self.assertEqual(status, 404)
        synth.assert_not_called()

    def test_api_used_by_the_tray_app_still_works(self):
        status, _, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["web_ui"])
        self.assertFalse(data["web_ui_active"])
        self.assertEqual(self.request("GET", "/api/status")[0], 200)

    def test_page_is_served_when_turned_on(self):
        with mock.patch.object(app, "WEB_UI_ENABLED", True):
            self.assertEqual(self.request("GET", "/index.html")[0], 200)

    def test_page_is_served_without_host_audio(self):
        # The browser is then the only way to hear chat.
        with mock.patch.object(app, "audio_enabled", False):
            self.assertEqual(self.request("GET", "/index.html")[0], 200)

    def test_saving_the_option_applies_without_restart(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict("os.environ", {"TWITCHTTS_CONFIG_DIR": tmp}), \
                mock.patch.object(app, "CONFIG", {"twitch_channel": "chan"}):
            status, _, _ = self.request(
                "POST", "/api/config", body=json.dumps({"web_ui": True}),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(app.WEB_UI_ENABLED)
            self.assertEqual(self.request("GET", "/index.html")[0], 200)
            saved = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["web_ui"])


class RememberChoiceTests(HTTPTestBase):
    """An engine or voice picked in the main window survives a restart."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        start = {"twitch_channel": "chan", "tts_mode": "piper", "espeak_voice": "en-us"}
        self.write(start)
        for patcher in (
            mock.patch.dict("os.environ", {"TWITCHTTS_CONFIG_DIR": tmp.name}),
            mock.patch.object(app, "CONFIG", dict(start)),
            mock.patch.object(app, "TTS_MODE", "piper"),
            mock.patch.object(app, "ESPEAK_VOICE", "en-us"),
            mock.patch.object(app, "mode_unsupported", return_value=None),
            mock.patch.object(app, "_load_engine"),
            mock.patch.object(app, "_release_engine"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(app.engine_ready.set)

    def write(self, cfg):
        self.path.write_text(json.dumps(cfg), encoding="utf-8")

    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def post(self, path, payload):
        return self.request("POST", path, body=json.dumps(payload),
                            headers={"Content-Type": "application/json"})[0]

    def test_each_engine_is_saved(self):
        for mode in ("espeak", "edge", "system", "piper"):
            with self.subTest(mode=mode):
                self.assertEqual(self.post("/api/voice", {"mode": mode}), 200)
                self.assertEqual(self.saved()["tts_mode"], mode)
        self.assertEqual(self.saved()["twitch_channel"], "chan")

    def test_voice_is_saved_under_its_engine(self):
        self.assertEqual(self.post("/api/voice", {"mode": "espeak", "voice": "sv"}), 200)
        self.assertEqual(self.saved()["espeak_voice"], "sv")
        self.assertNotIn("tts_voice", self.saved())

    def test_voice_pick_on_a_fallback_engine_keeps_the_saved_engine(self):
        with mock.patch.object(app, "TTS_MODE", "espeak"):
            self.assertEqual(self.post("/api/voice", {"voice": "sv"}), 200)
        self.assertEqual(self.saved()["tts_mode"], "piper")
        self.assertEqual(self.saved()["espeak_voice"], "sv")

    def test_changes_the_window_wrote_are_kept(self):
        self.write({**self.saved(), "setup_done": True})
        self.assertEqual(self.post("/api/voice", {"mode": "espeak"}), 200)
        self.assertTrue(self.saved()["setup_done"])
        self.write({**self.saved(), "setup_done": "later"})
        self.assertEqual(self.post("/api/config", {"max_chars": app.MAX_CHARS}), 200)
        self.assertEqual(self.saved()["setup_done"], "later")

    def test_unwritable_config_still_switches(self):
        with mock.patch.object(app, "save_config", side_effect=OSError("read-only")):
            self.assertEqual(self.post("/api/voice", {"mode": "espeak"}), 200)
            self.assertEqual(app.TTS_MODE, "espeak")


class BundleExposureTests(HTTPTestBase):
    def setUp(self):
        # Simulates the bundle directory holding config and sources next to
        # the web UI, as in a development checkout.
        (self.root / "config.json").write_text('{"secret": "channel"}', encoding="utf-8")
        (self.root / "app.py").write_text("print('source')", encoding="utf-8")

    def test_private_files_are_not_served(self):
        for path in ("/config.json", "/app.py", "/config.example.json"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertEqual(status, 404)
                self.assertNotIn(b"secret", body)

    def test_ui_files_are_still_served(self):
        for path in ("/", "/index.html", "/styles.css"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 200)

    def test_hardening_headers_are_present(self):
        _, headers, _ = self.request("GET", "/")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")


class HelperUnitTests(unittest.TestCase):
    def test_host_allowed(self):
        self.assertTrue(app.host_allowed(None))
        self.assertTrue(app.host_allowed("localhost"))
        self.assertTrue(app.host_allowed("LOCALHOST:8080"))
        self.assertTrue(app.host_allowed("127.0.0.1:65535"))
        self.assertTrue(app.host_allowed("[::1]:8080"))
        self.assertTrue(app.host_allowed("::1"))
        self.assertTrue(app.host_allowed("localhost.:8080"))
        self.assertFalse(app.host_allowed(""))
        self.assertFalse(app.host_allowed("evil.example:8080"))
        self.assertFalse(app.host_allowed("127.0.0.1.evil.example"))
        self.assertFalse(app.host_allowed("localhost:abc"))
        self.assertFalse(app.host_allowed("localhost:80:90"))

    def test_fetch_site_allowed(self):
        self.assertTrue(app.fetch_site_allowed(None))
        self.assertTrue(app.fetch_site_allowed("same-origin"))
        self.assertTrue(app.fetch_site_allowed("none"))
        self.assertFalse(app.fetch_site_allowed("cross-site"))
        self.assertFalse(app.fetch_site_allowed("same-site"))
        self.assertTrue(app.fetch_site_allowed("same-site", "http://localhost:8080"))
        self.assertFalse(app.fetch_site_allowed("same-site", "https://evil.example"))

    def test_static_path_allowed(self):
        for path in ("/", "/index.html", "/styles.css", "/favicon.ico",
                     "/assets/twitchtts.svg", "/assets/icon.png"):
            with self.subTest(path=path):
                self.assertTrue(app.static_path_allowed(path))
        for path in ("/config.json", "/app.py", "/assets/../app.py", "/assets/x.exe",
                     "/assets/", "/..%2fapp.py", "/piper-voices/a.onnx"):
            with self.subTest(path=path):
                self.assertFalse(app.static_path_allowed(path))


if __name__ == "__main__":
    unittest.main()
