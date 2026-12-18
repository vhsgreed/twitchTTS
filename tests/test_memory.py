"""Tests for the memory limits: loaded Piper voices and heap trimming."""

import unittest
from unittest import mock

import memtrim
import piper_engine


class LoadedVoiceLimitTests(unittest.TestCase):
    def setUp(self):
        self.saved = dict(piper_engine._loaded)
        piper_engine._loaded.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        piper_engine._loaded.clear()
        piper_engine._loaded.update(self.saved)

    def test_keeps_only_most_recent_voices(self):
        with mock.patch.object(piper_engine, "_load_lean", side_effect=lambda path: object()) as load:
            for name in ("a", "b", "a", "c"):
                piper_engine.preload(name)
        self.assertEqual(list(piper_engine._loaded), ["a", "c"])
        self.assertEqual(load.call_count, 3)  # "a" was reused, not reloaded

    def test_limit_matches_constant(self):
        with mock.patch.object(piper_engine, "_load_lean", side_effect=lambda path: object()):
            for i in range(piper_engine.MAX_LOADED_VOICES + 3):
                piper_engine.preload(f"v{i}")
        self.assertEqual(len(piper_engine._loaded), piper_engine.MAX_LOADED_VOICES)


class MemTrimTests(unittest.TestCase):
    def test_trim_and_name_never_raise(self):
        memtrim.trim_heap()
        memtrim.set_process_name("x" * 40)  # truncated, not an error


if __name__ == "__main__":
    unittest.main()
