"""Tests for running Piper in a helper process that can be ended."""

import sys
import unittest
from pathlib import Path
from unittest import mock

import piper_engine

FAKE = str(Path(__file__).with_name("fake_piper_worker.py"))


class PiperWorkerTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(piper_engine, "_worker_command", return_value=[sys.executable, FAKE]),
            mock.patch.object(piper_engine, "USE_WORKER_PROCESS", True),
            mock.patch.object(piper_engine, "_worker", piper_engine._Worker()),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(lambda: piper_engine.unload_all())

    def pid(self, audio: bytes) -> int:
        return int(audio.rsplit(b":", 1)[1])

    def test_speaks_through_the_helper(self):
        audio = piper_engine.synthesize("hello", "en_US-joe-medium")
        self.assertTrue(audio.startswith(b"RIFF"))
        self.assertIn(b"en_US-joe-medium:hello", audio)
        self.assertEqual(piper_engine.loaded_voices(), ["en_US-joe-medium"])

    def test_helper_is_reused_between_messages(self):
        a = piper_engine.synthesize("one", "v")
        b = piper_engine.synthesize("two", "v")
        self.assertEqual(self.pid(a), self.pid(b))

    def test_unload_ends_the_helper(self):
        piper_engine.preload("v")
        proc = piper_engine._worker.proc
        piper_engine.unload_all()
        self.assertIsNotNone(proc.poll())
        self.assertEqual(piper_engine.loaded_voices(), [])

    def test_a_crashed_helper_fails_one_message_then_restarts(self):
        first = self.pid(piper_engine.synthesize("one", "v"))
        with self.assertRaises(RuntimeError):
            piper_engine.synthesize("crash", "v")
        again = self.pid(piper_engine.synthesize("two", "v"))
        self.assertNotEqual(first, again)

    def test_a_hung_helper_is_killed_after_the_timeout(self):
        with mock.patch.object(piper_engine, "SPEAK_TIMEOUT", 1.0), \
                mock.patch.object(piper_engine, "LOAD_TIMEOUT", 1.0):
            with self.assertRaisesRegex(RuntimeError, "did not answer"):
                piper_engine.synthesize("hang", "v")
        self.assertIn(b"after", piper_engine.synthesize("after", "v"))

    def test_an_error_in_the_helper_keeps_it_running(self):
        first = self.pid(piper_engine.synthesize("one", "v"))
        with self.assertRaisesRegex(RuntimeError, "model exploded"):
            piper_engine.synthesize("boom", "v")
        self.assertEqual(first, self.pid(piper_engine.synthesize("two", "v")))


if __name__ == "__main__":
    unittest.main()
