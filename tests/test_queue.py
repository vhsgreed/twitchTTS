"""Tests for the host-audio queue limits, cooldown, and voice overrides."""

import queue
import time
import unittest
from unittest import mock

import app


class SpeechQueueTests(unittest.TestCase):
    def setUp(self):
        self.saved = (app.speech_queue, dict(app.user_voices))
        self.addCleanup(self._restore)
        app.user_voices.clear()

    def _restore(self):
        app.speech_queue, voices = self.saved
        app.user_voices.clear()
        app.user_voices.update(voices)

    def test_no_queue_is_a_silent_noop(self):
        app.speech_queue = None
        app.enqueue_speech("u", "hello")  # must not raise

    def test_items_are_enqueued_with_the_speaker_voice(self):
        app.speech_queue = queue.Queue(maxsize=4)
        app.enqueue_speech("alice", "one", first=True)
        self.assertEqual(app.speech_queue.get_nowait(),
                         ("alice", "one", app.resolve_voice("alice"), True, False))

    def test_full_queue_drops_the_oldest(self):
        app.speech_queue = queue.Queue(maxsize=2)
        with mock.patch.object(app, "app_log") as log:
            for text in ("one", "two", "three"):
                app.enqueue_speech("u", text)
        remaining = [app.speech_queue.get_nowait()[1] for _ in range(app.speech_queue.qsize())]
        self.assertEqual(remaining, ["two", "three"])
        self.assertTrue(any("dropped oldest" in str(call) for call in log.call_args_list))

    def test_queue_never_exceeds_its_maxsize(self):
        app.speech_queue = queue.Queue(maxsize=3)
        with mock.patch.object(app, "app_log"):
            for i in range(50):
                app.enqueue_speech("u", f"m{i}")
                self.assertLessEqual(app.speech_queue.qsize(), 3)
        texts = [app.speech_queue.get_nowait()[1] for _ in range(app.speech_queue.qsize())]
        self.assertEqual(texts, ["m47", "m48", "m49"])

    def test_viewer_voice_override_is_used(self):
        app.speech_queue = queue.Queue(maxsize=2)
        app.user_voices["alice"] = "en-US-GuyNeural"
        with mock.patch.object(app, "get_active_voices", return_value=[{"name": "en-US-GuyNeural"}]):
            app.enqueue_speech("alice", "hi")
        self.assertEqual(app.speech_queue.get_nowait()[2], "en-US-GuyNeural")

    def test_unknown_override_falls_back_to_the_engine_voice(self):
        app.speech_queue = queue.Queue(maxsize=2)
        app.user_voices["alice"] = "../../etc/passwd"
        with mock.patch.object(app, "get_active_voices", return_value=[{"name": "en-US-JennyNeural"}]):
            app.enqueue_speech("alice", "hi")
        self.assertEqual(app.speech_queue.get_nowait()[2], app.current_voice())


class CooldownTests(unittest.TestCase):
    def setUp(self):
        saved = (app.COOLDOWN_SECONDS, dict(app.last_speak_time))
        self.addCleanup(self._restore, *saved)
        app.last_speak_time.clear()

    @staticmethod
    def _restore(seconds, times):
        app.COOLDOWN_SECONDS = seconds
        app.last_speak_time.clear()
        app.last_speak_time.update(times)

    def test_zero_cooldown_always_allows(self):
        app.COOLDOWN_SECONDS = 0
        self.assertTrue(app.check_cooldown("a"))
        self.assertTrue(app.check_cooldown("a"))

    def test_second_message_inside_the_window_is_blocked(self):
        app.COOLDOWN_SECONDS = 5
        self.assertTrue(app.check_cooldown("a"))
        self.assertFalse(app.check_cooldown("a"))
        self.assertTrue(app.check_cooldown("b"))

    def test_window_expiry_allows_again(self):
        app.COOLDOWN_SECONDS = 5
        self.assertTrue(app.check_cooldown("a"))
        app.last_speak_time["a"] = time.monotonic() - 6
        self.assertTrue(app.check_cooldown("a"))

    def test_table_is_pruned_when_it_grows(self):
        app.COOLDOWN_SECONDS = 1
        now = time.monotonic()
        for i in range(1001):
            app.last_speak_time[f"old{i}"] = now - 700
        app.last_speak_time["fresh"] = now
        app.check_cooldown("newcomer")
        self.assertLess(len(app.last_speak_time), 1001)


class OriginPolicyTests(unittest.TestCase):
    def test_loopback_origins_allowed(self):
        for origin in (None, "", "http://localhost:8080", "http://127.0.0.1:8080",
                       "https://[::1]:9000", "http://LOCALHOST"):
            with self.subTest(origin=origin):
                self.assertTrue(app.origin_allowed(origin))

    def test_external_origins_rejected(self):
        for origin in ("https://evil.example", "http://127.0.0.1.evil.example",
                       "null", "http://localhost.evil.example:8080"):
            with self.subTest(origin=origin):
                self.assertFalse(app.origin_allowed(origin))

    def test_header_origin_reads_origin_or_referer(self):
        raw = "GET / HTTP/1.1\r\nHost: x\r\nOrigin: http://localhost:1\r\n\r\n"
        self.assertEqual(app.header_origin(raw), "http://localhost:1")
        raw = "GET / HTTP/1.1\r\nReferer: http://127.0.0.1/\r\n\r\n"
        self.assertEqual(app.header_origin(raw), "http://127.0.0.1/")
        self.assertIsNone(app.header_origin("GET / HTTP/1.1\r\n\r\n"))


if __name__ == "__main__":
    unittest.main()
